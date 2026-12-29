# Delivery in zone, online pay, success

Goal: full delivery path with online pay and a successful YooKassa stand-in.

Base URL: `http://127.0.0.1:8000`

On the current stand YooKassa is not connected. This test needs a YooKassa stand-in: set non-empty `YOOKASSA_SHOP_ID`, `YOOKASSA_SECRET_KEY`, `YOOKASSA_RETURN_URL`, `IIKO_ONLINE_PAYMENT_TYPE_ID`, and replace answers from `POST/GET https://api.yookassa.ru/v3/payments...`.

The stand-in `POST /v3/payments` answer must be HTTP `200` with a non-empty `id` and a non-empty `confirmation.confirmation_url`. The guest API copies `confirmation.confirmation_url` into `confirmation_url`. It does not return `yookassa_payment_id`. Save `yookassa_payment_id` from the stand-in create `id`.

After payment the server looks up `IIKO_ONLINE_PAYMENT_TYPE_ID` in iiko `POST /api/1/payment_types`. That id is a server setting. `GET /place/payment-types` returns guest checkout methods (`on_receipt`, and `online` only when YooKassa checkout is open), not iiko payment type ids.

On the current stand `SMSRU_API_ID` is empty, so the login code is `0000`.

`{PHONE}` is a phone the API accepts: `+7` and ten digits, or 10 digits, or 11 digits starting with `7` or `8`. Spaces, brackets, and hyphens are allowed.

The place must be open: `POST /me/orders` returns `422` with `detail="place is closed"` when `GET /place` has `open=false`. On 2026-12-27 `GET /place` returned `open=true`.

Item: `service_id=104138`, `product_id=cb7c6eba-092d-414b-b5c7-305715d61b8a`, price `200.0`. On 2026-12-27 `GET /services/104138/menu` returned this dish as `Банановый кекс`, `stopped=false`, default size price `200.0`. `GET /stop-list/cb7c6eba-092d-414b-b5c7-305715d61b8a` returned `stopped=false`.

Address in zone, checked with `POST /place/delivery` on 2026-12-27:

- street: `улица Пирогова`
- house: `8`
- latitude: `42.9720885`
- longitude: `47.5065288`
- `in_zone`: `true`
- `duration_minutes`: `60`
- `delivery_fee`: `null`

Finish the webhook before `payment_expires_at`. The guest has 15 minutes to pay. JSON requests use `Content-Type: application/json`.

```mermaid
sequenceDiagram
    participant Tester
    participant GuestAPI as Guest API
    participant YooKassa as YooKassa stand-in

    Tester->>GuestAPI: POST /auth/call {phone: PHONE}
    GuestAPI-->>Tester: 200 phone
    Tester->>GuestAPI: POST /auth/code {phone, code 0000}
    GuestAPI-->>Tester: 200 access_token
    Tester->>GuestAPI: POST /place/delivery
    GuestAPI-->>Tester: 200 in_zone true, delivery_fee
    Tester->>GuestAPI: POST /me/addresses (Bearer access_token)
    GuestAPI-->>Tester: 200 id as address_id
    Note over Tester: create UUID order_key
    Tester->>GuestAPI: POST /me/orders (Bearer, Idempotency-Key order_key)
    GuestAPI->>YooKassa: POST /v3/payments
    YooKassa-->>GuestAPI: id, confirmation.confirmation_url
    GuestAPI-->>Tester: 200 id, confirmation_url, payment_expires_at
    Note over Tester: save order_id = id, yookassa_payment_id = stand-in id
    Tester->>GuestAPI: GET /me/orders/{order_id} (Bearer access_token)
    GuestAPI-->>Tester: 200 submit_state pending, guest_status null
    Note over YooKassa: GET /v3/payments/{yookassa_payment_id} returns status succeeded
    Tester->>GuestAPI: POST /yookassa/webhook {object.id: yookassa_payment_id}
    GuestAPI->>YooKassa: GET /v3/payments/{yookassa_payment_id}
    YooKassa-->>GuestAPI: status succeeded
    GuestAPI-->>Tester: 200
    loop until submit_state accepted and guest_status Оплачен
        Tester->>GuestAPI: GET /me/orders/{order_id} (Bearer access_token)
        GuestAPI-->>Tester: 200 fulfillment delivery
    end
```

## Step 1

`POST /auth/call`

```json
{"phone": "{PHONE}"}
```

Expected: `200`. Save the response field `phone` as `phone`. Do not keep the raw `{PHONE}` if it differs from the normalized `+7` value.

## Step 2

`POST /auth/code`

```json
{"phone": "{phone}", "code": "0000"}
```

Expected: `200`. Save `access_token`. `token_type` is `bearer`. Every later guest call under `/me` uses `Authorization: Bearer {access_token}`. `POST /yookassa/webhook` does not use this header.

## Step 3

`POST /place/delivery`

```json
{
  "latitude": 42.9720885,
  "longitude": 47.5065288,
  "dishes_total": 200.0,
  "time": "asap"
}
```

Expected: `200`, `in_zone=true`. Save `delivery_fee`. On the current stand `delivery_fee` is `null` and `duration_minutes` is `60`.

## Step 4

`POST /me/addresses`

Headers: `Authorization: Bearer {access_token}`

```json
{
  "title": "Пирогова 8",
  "street": "улица Пирогова",
  "house": "8",
  "latitude": 42.9720885,
  "longitude": 47.5065288
}
```

Expected: `200`. Save the response field `id` as `address_id`. The body has no field named `address_id`.

## Step 5

Create a UUID and save it as `order_key`. This value is the `Idempotency-Key` and becomes the order `id`.

## Step 6

`POST /me/orders`

Headers: `Authorization: Bearer {access_token}`, `Idempotency-Key: {order_key}`

```json
{
  "payment": "online",
  "fulfillment": "delivery",
  "address_id": "{address_id}",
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

Expected: `200`. Save the response field `id` as `order_id`. `order_id` equals `order_key`. Also save `confirmation_url` and `payment_expires_at`. The guest body has no `yookassa_payment_id`.

On the YooKassa stand-in, this step produces one `POST /v3/payments`. Save that response `id` as `yookassa_payment_id`. `confirmation_url` equals the stand-in `confirmation.confirmation_url`. The stand-in amount is dishes plus delivery: `amount.currency` is `RUB`, and `amount.value` is the dish total plus `delivery_fee`. If the saved `delivery_fee` is `null`, delivery counts as zero and `amount.value` is `200.00`.

## Step 7

`GET /me/orders/{order_id}`

Headers: `Authorization: Bearer {access_token}`

Use `{order_id}` from Step 6, not `{address_id}` and not `{yookassa_payment_id}`.

Expected: `200`, `submit_state=pending`, `guest_status=null`. An unpaid online order is read from the local row. Do not send the webhook until this GET has been recorded.

## Step 8

YooKassa stand-in: `GET /v3/payments/{yookassa_payment_id}` returns HTTP `200` and `status=succeeded`. The webhook body is not the payment status. The server reads the status from this GET.

`POST /yookassa/webhook`

```json
{"object": {"id": "{yookassa_payment_id}"}}
```

Expected: `200`. This status only means the notification was accepted. It does not prove the order is paid. Use `{yookassa_payment_id}` from the stand-in create call, not `order_id` and not `confirmation_url`.

## Step 9

Poll `GET /me/orders/{order_id}` with `Authorization: Bearer {access_token}`. Use `{order_id}` from Step 6, not `{address_id}` and not `{yookassa_payment_id}`.

Each poll: expected `200`. While `submit_state=pending`, repeat GET. Stop when `submit_state=accepted` and `guest_status="Оплачен"`. Check `fulfillment=delivery`. While the kitchen status is `Unconfirmed`, `WaitCooking`, or `ReadyForCooking`, the label stays `Оплачен`.
