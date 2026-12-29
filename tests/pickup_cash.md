# Pickup, pay on receipt

Goal: the guest opens the menu, places a pickup order with `on_receipt`, and checks the order status.

Base URL: `http://127.0.0.1:8000`

On the current stand `SMSRU_API_ID` is empty, so the login code is `0000`.

`{PHONE}` is any Russian number that `POST /auth/call` accepts: 10 digits, or 11 digits starting with `7` or `8`. The scenario does not fix one concrete number. After Step 6, use only the normalized `phone` from the response.

Item from `GET /services/104138/menu` on 2026-12-27:

- `service_id`: `104138`
- `product_id`: `cb7c6eba-092d-414b-b5c7-305715d61b8a`
- name: `Банановый кекс`
- `size_id`: `null`
- price: `200.0`
- `stopped`: `false`

Public calls (`/place`, `/services`, `/services/104138/menu`, `/stop-list/...`, `/place/payment-types`, `/auth/*`) do not need a guest token. Every `/me` and `/me/...` call sends `Authorization: Bearer {access_token}`.

Pickup does not use an address. Do not send `address_id` in `POST /me/orders`. The order `time` is `asap`; saved `slots` are not substituted into the order body.

```mermaid
sequenceDiagram
    participant Tester
    participant GuestAPI as Guest API
    Tester->>GuestAPI: GET /place
    GuestAPI-->>Tester: 200 open=true, slots
    Tester->>GuestAPI: GET /services
    GuestAPI-->>Tester: 200 items[].id includes 104138
    Tester->>GuestAPI: GET /services/104138/menu
    GuestAPI-->>Tester: 200 product_id, size_id null, price 200.0, stopped=false
    Tester->>GuestAPI: GET /stop-list/cb7c6eba-092d-414b-b5c7-305715d61b8a
    GuestAPI-->>Tester: 200 stopped=false
    Tester->>GuestAPI: GET /place/payment-types
    GuestAPI-->>Tester: 200 payment_types[].payment includes on_receipt
    Tester->>GuestAPI: POST /auth/call {phone: PHONE}
    GuestAPI-->>Tester: 200 phone
    Tester->>GuestAPI: POST /auth/code {phone, code: 0000}
    GuestAPI-->>Tester: 200 access_token
    Tester->>GuestAPI: GET /me
    GuestAPI-->>Tester: 200 phone matches normalized number
    Note over Tester: create UUID order_key
    Tester->>GuestAPI: POST /me/orders Idempotency-Key=order_key, fulfillment=pickup, payment=on_receipt
    GuestAPI-->>Tester: 200 {id: order_key}
    loop until submit_state is accepted or failed
        Tester->>GuestAPI: GET /me/orders/{order_id}
        GuestAPI-->>Tester: 200 submit_state, guest_status
    end
    loop until guest_status changes or the tester ends the wait
        Tester->>GuestAPI: GET /me/orders/{order_id}
        GuestAPI-->>Tester: 200 guest_status
    end
    Tester->>GuestAPI: GET /me/orders
    GuestAPI-->>Tester: 200 orders from iiko archive
```

## Step 1

`GET /place`

Expected: `200`, `open=true`. Save `slots`.

## Step 2

`GET /services`

Expected: `200`. The body is `{"items": [...]}`. Save `items[].id`. Confirm that `104138` is one of those ids. Use `service_id=104138`.

## Step 3

`GET /services/104138/menu`

Expected: `200`. In `categories[].items[]` find `product_id` `cb7c6eba-092d-414b-b5c7-305715d61b8a` with name `Банановый кекс`. Save `product_id`, `sizes[].size_id`, `sizes[].price`, and `stopped`. For this item on the current stand: `size_id=null`, price `200.0`, `stopped=false`.

## Step 4

`GET /stop-list/cb7c6eba-092d-414b-b5c7-305715d61b8a`

Do not add a `size_id` query parameter: the cake size is `null`.

Expected: `200`, `stopped=false`.

## Step 5

`GET /place/payment-types`

Expected: `200`. The body is `{"payment_types": [...]}`. Each item has `payment` equal to `on_receipt` or `online`. On the current stand the list is `[{"payment": "on_receipt"}]`. `online` is absent while YooKassa checkout is closed. The guest still sends `payment=on_receipt` in `POST /me/orders`, not an iiko payment type id.

## Step 6

`POST /auth/call`

```json
{"phone": "{PHONE}"}
```

Expected: `200`, body `{"phone": "<normalized +7...>"}`. Save the response field `phone`. Do not reuse the raw `{PHONE}` value in later steps.

## Step 7

`POST /auth/code`

```json
{"phone": "{phone}", "code": "0000"}
```

Expected: `200`. Save `access_token` from the body. `token_type` is `bearer`.

## Step 8

`GET /me`

Headers: `Authorization: Bearer {access_token}`

Expected: `200`, `phone` equals the normalized `phone` saved in Step 6.

## Step 9

Create a UUID and save it as `order_key`. Use this same value as `Idempotency-Key` and as `order_id`.

## Step 10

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
      "size_id": null,
      "quantity": 1
    }
  ],
  "comment": "e2e pickup on_receipt",
  "time": "asap"
}
```

Expected: `200`, body `{"id": "{order_key}"}`. Fields `confirmation_url` and `payment_expires_at` are absent. Save `id` as `order_id`. `{order_id}` equals `{order_key}`. Do not send `address_id`.

## Step 11

`GET /me/orders/{order_id}`

Headers: `Authorization: Bearer {access_token}`

Use `{order_id}` from Step 10.

Expected: `200`. Right after create, `submit_state=pending` and `guest_status=null` are allowed. Repeat GET until `submit_state` is `accepted` or `failed`. On `accepted` for pay on receipt, expect `guest_status="Принят"` and `fulfillment=pickup`. Save `items`, `dishes_total`, `total`, `guest_status`. On this stand also expect `dishes_total="200.00"`, `delivery_fee=null`, and `total="200.00"`. `items` has one line: `product_id=cb7c6eba-092d-414b-b5c7-305715d61b8a`, `quantity=1`, `unit_price="200.00"`.

On `failed`, `guest_status` is `null`. Stop polling.

## Step 12

Repeat `GET /me/orders/{order_id}` with `Authorization: Bearer {access_token}` until `guest_status` differs from the value saved in Step 11, or until the tester ends the wait. The scenario file does not define a numeric wait limit.

Expected: `200`. `guest_status` is one of: `Принят`, `Готовится`, `Готов к выдаче`, `Передан курьеру`, `Выполнен`, `Отменён`. For pickup, kitchen status `Waiting` maps to `Готов к выдаче`.

## Step 13

`GET /me/orders`

Headers: `Authorization: Bearer {access_token}`

Expected: `200`. The body is `{"orders": [...]}`. History comes from the iiko archive. A local pickup row is not added to history by itself. If iiko already returned this order in the archive, `orders` contains an object with `id={order_id}`. If that object is absent, Step 13 still passes when the status is `200`: absence only means the archive has not returned the order yet.
