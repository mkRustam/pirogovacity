# Delivery in zone, pay on receipt

Goal: save an address in the delivery zone, check the delivery quote, place a delivery order with `on_receipt`, and check the order status.

Base URL: `http://127.0.0.1:8000`

On the current stand `SMSRU_API_ID` is empty, so the login code is `0000`.

`{PHONE}` is any Russian number that `POST /auth/call` accepts: 10 digits, or 11 digits starting with `7` or `8`. The scenario does not fix one concrete number. After Step 1, use only the normalized `phone` from the response.

Item from `GET /services/104138/menu` on 2026-12-27:

- `service_id`: `104138`
- `product_id`: `cb7c6eba-092d-414b-b5c7-305715d61b8a`
- name: `Банановый кекс`
- `size_id`: `null`
- price: `200.0`

Address in zone, checked with `POST /place/delivery` on 2026-12-27:

- street: `улица Пирогова`
- house: `4`
- latitude: `42.9722222`
- longitude: `47.5063219`
- `in_zone`: `true`
- `duration_minutes`: `60`
- `delivery_fee`: `null`

`GET /place` on the same day returned name `Мой ресторан` and address `Республика Дагестан, Махачкала, ул. Кирова, д. 52`. The pin for Pirogova 4 is still inside the delivery zone.

Public calls (`/auth/*`, `/place`, `/place/delivery`, `/services/104138/menu`) do not need a guest token. Every `/me/...` call sends `Authorization: Bearer {access_token}`.

```mermaid
sequenceDiagram
    participant Tester
    participant GuestAPI as Guest API
    Tester->>GuestAPI: POST /auth/call {phone: PHONE}
    GuestAPI-->>Tester: 200 phone
    Tester->>GuestAPI: POST /auth/code {phone, code: 0000}
    GuestAPI-->>Tester: 200 access_token
    Tester->>GuestAPI: GET /place
    GuestAPI-->>Tester: 200 open=true
    Tester->>GuestAPI: GET /services/104138/menu
    GuestAPI-->>Tester: 200 product_id, price 200.0
    Tester->>GuestAPI: POST /place/delivery {lat, lon, dishes_total: 200.0, time: asap}
    GuestAPI-->>Tester: 200 in_zone=true, delivery_fee, duration_minutes
    Tester->>GuestAPI: POST /me/addresses {Pirogova 4 pin}
    GuestAPI-->>Tester: 200 id as address_id
    Tester->>GuestAPI: GET /me/addresses
    GuestAPI-->>Tester: 200 list contains address_id
    Note over Tester: create UUID order_key
    Tester->>GuestAPI: POST /me/orders Idempotency-Key=order_key, fulfillment=delivery, payment=on_receipt, address_id
    GuestAPI-->>Tester: 200 {id: order_key}
    loop until submit_state is accepted or failed
        Tester->>GuestAPI: GET /me/orders/{order_id}
        GuestAPI-->>Tester: 200 submit_state, fulfillment, dishes_total, delivery_fee, total
    end
    Tester->>GuestAPI: GET /me/orders/{order_id} after accepted
    GuestAPI-->>Tester: 200 guest_status from kitchen read
```

## Step 1

`POST /auth/call`

```json
{"phone": "{PHONE}"}
```

Expected: `200`, body `{"phone": "<normalized +7...>"}`. Save the response field `phone`. Do not reuse the raw `{PHONE}` value in later steps.

## Step 2

`POST /auth/code`

```json
{"phone": "{phone}", "code": "0000"}
```

Expected: `200`. Save `access_token` from the body. `token_type` is `bearer`.

## Step 3

`GET /place`

Expected: `200`, `open=true`.

## Step 4

`GET /services/104138/menu`

Expected: `200`. In `categories[].items[]` find `product_id` `cb7c6eba-092d-414b-b5c7-305715d61b8a` with name `Банановый кекс`. Save that `product_id`. Save the cake price from `sizes[].price` of that item: `200.0`. The size on this stand has `size_id=null`.

## Step 5

`POST /place/delivery`

```json
{
  "latitude": 42.9722222,
  "longitude": 47.5063219,
  "dishes_total": 200.0,
  "time": "asap"
}
```

Expected: `200`, `in_zone=true`. Save `delivery_fee` and `duration_minutes`. On the current stand `delivery_fee` is `null` and `duration_minutes` is `60`.

## Step 6

`POST /me/addresses`

Headers: `Authorization: Bearer {access_token}`

```json
{
  "title": "Пирогова 4",
  "street": "улица Пирогова",
  "house": "4",
  "apartment": "1",
  "entrance": "1",
  "floor": "2",
  "intercom": "1",
  "latitude": 42.9722222,
  "longitude": 47.5063219
}
```

Expected: `200`. Save the response field `id` as `address_id`. Do not use `title` or any other field as the address id.

## Step 7

`GET /me/addresses`

Headers: `Authorization: Bearer {access_token}`

Expected: `200`. The body has `limit` 5 and `items`. `items` contains an object whose `id` equals `{address_id}`.

## Step 8

Create a UUID and save it as `order_key`. Use this same value as `Idempotency-Key` and as `order_id`.

## Step 9

`POST /me/orders`

Headers: `Authorization: Bearer {access_token}`, `Idempotency-Key: {order_key}`

```json
{
  "payment": "on_receipt",
  "fulfillment": "delivery",
  "address_id": "{address_id}",
  "items": [
    {
      "service_id": "104138",
      "product_id": "cb7c6eba-092d-414b-b5c7-305715d61b8a",
      "size_id": null,
      "quantity": 1
    }
  ],
  "comment": "e2e delivery on_receipt",
  "time": "asap"
}
```

Expected: `200`, body `{"id": "{order_key}"}`. Fields `confirmation_url` and `payment_expires_at` are absent. Save `id` as `order_id`. `{order_id}` equals `{order_key}`. Use `{address_id}` from Step 6. Do not send street, house, or coordinates in this body. Do not omit `address_id`: delivery requires it.

## Step 10

`GET /me/orders/{order_id}`

Headers: `Authorization: Bearer {access_token}`

Use `{order_id}` from Step 9, not `{address_id}`.

Expected: `200`. Right after create, `submit_state=pending` and `guest_status=null` are allowed. Repeat this GET until `submit_state` is `accepted` or `failed`.

On `accepted` for pay on receipt, the GET that first returns `accepted` has `guest_status="Принят"`. Also expect `fulfillment=delivery` and `dishes_total="200.00"`. `delivery_fee` matches the fee saved in Step 5: if that fee is `null`, the order field is `null` and `total` equals `dishes_total`. If that fee is a number, the order field is that amount as a two-decimal string, and `total` is `dishes_total` plus the fee.

On `failed`, `guest_status` is `null`. Stop polling. Do not run Step 11.

## Step 11

If Step 10 reached `submit_state=accepted`, call `GET /me/orders/{order_id}` once more with `Authorization: Bearer {access_token}`.

The GET that first returned `accepted` does not read the kitchen. This extra GET does.

Expected: `200`, `id={order_id}`, `submit_state=accepted`. Save `guest_status`. The value is one of: `Принят`, `Готовится`, `Передан курьеру`, `Выполнен`, `Отменён`. Do not require `Готовится`: that label appears only when the kitchen status is `Waiting`, `CookingStarted`, or `CookingCompleted`.
