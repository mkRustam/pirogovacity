# Empty cart

Goal: the server rejects checkout with no items. The API has no cart resource. An empty cart on the server is `POST /me/orders` with `items: []`.

Base URL: `http://127.0.0.1:8000`

On the current stand `SMSRU_API_ID` is empty, so the login code is `0000`.

Replace `{PHONE}` with the guest phone used for this run. This scenario does not name a specific number. `POST /auth/call` returns the normalized `phone`.

`POST /me/orders` and `GET /me/orders/{order_key}` require `Authorization: Bearer {access_token}`. Without a valid token the empty-cart `POST` returns `401`, not `422`.

Send `"items": []`. Do not omit `items` and do not add a dish. A `422` from a missing `Idempotency-Key` or another field is not this check.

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
    Tester->>API: GET /services/104138/menu
    API-->>Tester: 200
    Note over Tester: do not add any dish, cart stays empty
    Note over Tester: create UUID and save as order_key
    Tester->>API: POST /me/orders items=[] Idempotency-Key={order_key}
    API-->>Tester: 422 items too_short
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

`GET /services/104138/menu`

Expected: `200`. Do not copy any `product_id` from this menu into the order. The client cart stays empty, so no items go into the order.

## Step 4

Create a UUID and save it as `order_key`. Use this same value as `Idempotency-Key` in step 5 and as the path id in step 6.

## Step 5

`POST /me/orders`

Headers: `Authorization: Bearer {access_token}`, `Idempotency-Key: {order_key}`

```json
{
  "payment": "on_receipt",
  "fulfillment": "pickup",
  "items": [],
  "time": "asap"
}
```

Expected: `422`, because `items` needs at least 1 element. `detail` is a validation list. It includes an error with `loc=["body","items"]`, `type="too_short"`, and `msg="List should have at least 1 item after validation, not 0"`. Do not treat `200` as success. No order is created.

## Step 6

`GET /me/orders/{order_key}`

Headers: `Authorization: Bearer {access_token}`

Expected: `404`, `detail="order not found"`.
