# Pickup, online pay, success

Goal: create an online pickup order, simulate a successful YooKassa payment, and check status `Оплачен`.

Base URL: `http://127.0.0.1:8000`

On the current stand YooKassa is not connected. This test needs a YooKassa stand-in: set non-empty `YOOKASSA_SHOP_ID`, `YOOKASSA_SECRET_KEY`, `YOOKASSA_RETURN_URL`, `IIKO_ONLINE_PAYMENT_TYPE_ID`, and replace answers from `POST/GET https://api.yookassa.ru/v3/payments...`.

The stand-in `POST /v3/payments` answer must be HTTP `200` with a non-empty `id` and a non-empty `confirmation.confirmation_url`. The guest API copies `confirmation.confirmation_url` into `confirmation_url`. It does not return `yookassa_payment_id`. Save `yookassa_payment_id` from the stand-in create `id`.

After payment the server looks up `IIKO_ONLINE_PAYMENT_TYPE_ID` in iiko `POST /api/1/payment_types`. That id is a server setting. `GET /place/payment-types` returns guest checkout methods (`on_receipt`, and `online` only when YooKassa checkout is open), not iiko payment type ids.

On the current stand `SMSRU_API_ID` is empty, so the login code is `0000`.

`{PHONE}` is a phone the API accepts: `+7` and ten digits, or 10 digits, or 11 digits starting with `7` or `8`. Spaces, brackets, and hyphens are allowed.

Item: `service_id=104138`, `product_id=cb7c6eba-092d-414b-b5c7-305715d61b8a`, price `200.0`. On 2026-12-27 `GET /services/104138/menu` returned this dish as `Банановый кекс`, `stopped=false`, default size price `200.0`.

Finish the webhook before `payment_expires_at`. The guest has 15 minutes to pay. JSON requests use `Content-Type: application/json`. Steps 1–4 need no `Authorization` header.

```mermaid
sequenceDiagram
    participant Tester
    participant GuestAPI as Guest API
    participant YooKassa as YooKassa stand-in
    participant iiko

    Tester->>GuestAPI: GET /place
    GuestAPI-->>Tester: 200 open true
    Tester->>GuestAPI: GET /services/104138/menu
    GuestAPI-->>Tester: 200 item on sale, price 200.0
    Tester->>GuestAPI: GET /stop-list/cb7c6eba-092d-414b-b5c7-305715d61b8a
    GuestAPI-->>Tester: 200 stopped false
    Tester->>GuestAPI: GET /place/payment-types
    GuestAPI-->>Tester: 200 payment_types[].payment includes online
    Tester->>GuestAPI: POST /auth/call {phone: PHONE}
    GuestAPI-->>Tester: 200 phone
    Tester->>GuestAPI: POST /auth/code {phone, code 0000}
    GuestAPI-->>Tester: 200 access_token
    Note over Tester: create UUID order_key
    Tester->>GuestAPI: POST /me/orders pickup online (Bearer, Idempotency-Key order_key)
    GuestAPI->>YooKassa: POST /v3/payments
    YooKassa-->>GuestAPI: id, confirmation.confirmation_url
    Note over GuestAPI,iiko: deliveries/create is not called
    GuestAPI-->>Tester: 200 id, confirmation_url, payment_expires_at
    Note over Tester: save order_id = id, yookassa_payment_id = stand-in id
    Tester->>GuestAPI: GET /me/orders/{order_id} (Bearer access_token)
    GuestAPI-->>Tester: 200 submit_state pending, guest_status null
    Note over YooKassa: GET /v3/payments/{yookassa_payment_id} returns status succeeded
    Tester->>GuestAPI: POST /yookassa/webhook {object.id: yookassa_payment_id}
    GuestAPI->>YooKassa: GET /v3/payments/{yookassa_payment_id}
    YooKassa-->>GuestAPI: status succeeded
    GuestAPI->>iiko: recheck stop-list and prices, then deliveries/create
    iiko-->>GuestAPI: correlation id
    GuestAPI-->>Tester: 200
    loop until submit_state accepted and guest_status Оплачен
        Tester->>GuestAPI: GET /me/orders/{order_id} (Bearer access_token)
        GuestAPI->>iiko: POST /api/1/commands/status
        iiko-->>GuestAPI: InProgress or Success
        GuestAPI-->>Tester: 200 pending, or accepted and Оплачен
    end
    Tester->>GuestAPI: POST /me/orders same Idempotency-Key and body (Bearer access_token)
    Note over GuestAPI,YooKassa: second POST /v3/payments is not created
    GuestAPI-->>Tester: 200 same id and confirmation_url
```

## Step 1

`GET /place`

Expected: `200`, `open=true`. If `open=false`, `POST /me/orders` returns `422` with `detail="place is closed"`.

## Step 2

`GET /services/104138/menu`

Expected: `200`. Find `product_id=cb7c6eba-092d-414b-b5c7-305715d61b8a`. Do not pick a different dish. Confirm `stopped=false` and the default size price `200.0`. Save that `product_id` and price.

## Step 3

`GET /stop-list/cb7c6eba-092d-414b-b5c7-305715d61b8a`

Expected: `200`, `stopped=false`.

## Step 4

`GET /place/payment-types`

Expected: `200`. The body is `{"payment_types": [...]}`. One of `payment_types[].payment` is `online`. If `online` is absent, stop: this scenario needs YooKassa checkout open. Do not send an iiko payment type id in `POST /me/orders`.

## Step 5

`POST /auth/call`

```json
{"phone": "{PHONE}"}
```

Expected: `200`. Save the response field `phone` as `phone`. Do not keep the raw `{PHONE}` if it differs from the normalized `+7` value.

## Step 6

`POST /auth/code`

```json
{"phone": "{phone}", "code": "0000"}
```

Expected: `200`. Save `access_token`. `token_type` is `bearer`. Every later guest call under `/me` uses `Authorization: Bearer {access_token}`. `POST /yookassa/webhook` does not use this header.

## Step 7

Create a UUID and save it as `order_key`. This value is the `Idempotency-Key` and becomes the order `id`.

## Step 8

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

Expected: `200`. Save the response field `id` as `order_id`. `order_id` equals `order_key`. Also save `confirmation_url` and `payment_expires_at`. The guest body has no `yookassa_payment_id`.

On the YooKassa stand-in, this step produces one `POST /v3/payments`. Save that response `id` as `yookassa_payment_id`. `confirmation_url` equals the stand-in `confirmation.confirmation_url`. Pickup has no delivery fee: `amount.currency` is `RUB` and `amount.value` is `200.00`. The guest API does not show whether iiko `deliveries/create` was called. Step 9 is the observable check: the unpaid order is still `pending` with `guest_status=null`.

## Step 9

`GET /me/orders/{order_id}`

Headers: `Authorization: Bearer {access_token}`

Expected: `200`, `submit_state=pending`, `guest_status=null`. An unpaid online order is read from the local row. Use `{order_id}` from Step 8.

## Step 10

YooKassa stand-in: `GET /v3/payments/{yookassa_payment_id}` returns HTTP `200` and `status=succeeded`. The webhook body is not the payment status. The server reads the status from this GET.

## Step 11

`POST /yookassa/webhook`

```json
{
  "event": "payment.succeeded",
  "object": { "id": "{yookassa_payment_id}" }
}
```

Expected: `200`. This status only means the notification was accepted. It does not prove the order is paid. Use `{yookassa_payment_id}` from the stand-in create call, not `order_id` and not `confirmation_url`. The server reads the payment from YooKassa, rechecks stop-list and prices, then creates the order in iiko.

## Step 12

Poll `GET /me/orders/{order_id}` with `Authorization: Bearer {access_token}`.

Each poll: expected `200`. While `submit_state=pending`, repeat GET. After iiko accepts the order, expect `guest_status="Оплачен"` and `submit_state=accepted`. While the kitchen status is `Unconfirmed`, `WaitCooking`, or `ReadyForCooking`, the label stays `Оплачен`.

## Step 13

Repeat `POST /me/orders` with the same headers, the same `Idempotency-Key: {order_key}`, and the same body as Step 8.

Expected: `200`, same `id` (`{order_id}`) and same `confirmation_url`. The YooKassa stand-in does not get a second `POST /v3/payments`.
