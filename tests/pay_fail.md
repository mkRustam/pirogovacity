# Online pay failed

Goal: simulate YooKassa status `canceled`.

Base URL: `http://127.0.0.1:8000`

On the current stand YooKassa is not connected. This test needs a YooKassa stand-in: set non-empty `YOOKASSA_SHOP_ID`, `YOOKASSA_SECRET_KEY`, `YOOKASSA_RETURN_URL`, `IIKO_ONLINE_PAYMENT_TYPE_ID`, and replace answers from `POST/GET https://api.yookassa.ru/v3/payments...`.

The stand-in `POST /v3/payments` answer must be HTTP `200` with a non-empty `id` and a non-empty `confirmation.confirmation_url`. The guest API copies `confirmation.confirmation_url` into `confirmation_url`. It does not return `yookassa_payment_id`. Save `yookassa_payment_id` from the stand-in create `id`.

After the order is created, `GET https://api.yookassa.ru/v3/payments/{yookassa_payment_id}` must return HTTP `200` and `status=canceled`. The webhook body is not the payment status. The server reads the status from this GET. If GET still returns `pending` or `succeeded`, the order is not cancelled by this webhook.

On the current stand `SMSRU_API_ID` is empty, so the login code is `0000`.

`{PHONE}` is a phone the API accepts: `+7` and ten digits, or 10 digits, or 11 digits starting with `7` or `8`. Spaces, brackets, and hyphens are allowed.

The place must be open: `POST /me/orders` returns `422` with `detail="place is closed"` when `GET /place` has `open=false`.

Item: `service_id=104138`, `product_id=cb7c6eba-092d-414b-b5c7-305715d61b8a`. JSON requests use `Content-Type: application/json`.

Finish the webhook before `payment_expires_at`. The guest has 15 minutes to pay. After that window the timeout job can cancel an unpaid order even without this webhook.

```mermaid
sequenceDiagram
    participant Tester
    participant GuestAPI as Guest API
    participant YooKassa as YooKassa stand-in

    Tester->>GuestAPI: POST /auth/call {phone: PHONE}
    GuestAPI-->>Tester: 200 phone
    Tester->>GuestAPI: POST /auth/code {phone, code 0000}
    GuestAPI-->>Tester: 200 access_token
    Note over Tester: create UUID order_key
    Tester->>GuestAPI: POST /me/orders (Bearer, Idempotency-Key order_key)
    GuestAPI->>YooKassa: POST /v3/payments
    YooKassa-->>GuestAPI: id, confirmation.confirmation_url
    GuestAPI-->>Tester: 200 id, confirmation_url, payment_expires_at
    Note over Tester: save order_id = id, yookassa_payment_id = stand-in id
    Note over YooKassa: GET /v3/payments/{yookassa_payment_id} returns status canceled
    Tester->>GuestAPI: POST /yookassa/webhook {object.id: yookassa_payment_id}
    GuestAPI->>YooKassa: GET /v3/payments/{yookassa_payment_id}
    YooKassa-->>GuestAPI: status canceled
    GuestAPI-->>Tester: 200
    Tester->>GuestAPI: GET /me/orders/{order_id} (Bearer access_token)
    GuestAPI-->>Tester: 200 submit_state cancelled, guest_status Отменён
    Tester->>GuestAPI: POST /yookassa/webhook same object.id
    GuestAPI->>YooKassa: GET /v3/payments/{yookassa_payment_id}
    YooKassa-->>GuestAPI: status canceled
    GuestAPI-->>Tester: 200
    Tester->>GuestAPI: GET /me/orders/{order_id} (Bearer access_token)
    GuestAPI-->>Tester: 200 still cancelled and Отменён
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

Create a UUID and save it as `order_key`. This value is the `Idempotency-Key` and becomes the order `id`.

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

On the YooKassa stand-in, this step produces one `POST /v3/payments`. Save that response `id` as `yookassa_payment_id`. `confirmation_url` equals the stand-in `confirmation.confirmation_url`. iiko `deliveries/create` is not called on this step.

If this call returns `422` with `detail="online payment is not available"`, the stand-in settings are not loaded. That is the live-stand check in `online_off.md`, not this test.

## Step 4

YooKassa stand-in: `GET /v3/payments/{yookassa_payment_id}` returns HTTP `200` and `status=canceled`.

`POST /yookassa/webhook`

```json
{
  "event": "payment.canceled",
  "object": { "id": "{yookassa_payment_id}" }
}
```

Expected: `200`. This status only means the notification was accepted. It does not prove the order is cancelled. Use `{yookassa_payment_id}` from the stand-in create call, not `order_id` and not `confirmation_url`. The server looks up the order by `object.id` and then by payment `metadata.order_id`. It cancels only when GET `status` is `canceled` and the order is still online, `pending`, and has no iiko `correlation_id`.

## Step 5

`GET /me/orders/{order_id}`

Headers: `Authorization: Bearer {access_token}`

Use `{order_id}` from Step 3, not `{yookassa_payment_id}`.

Expected: `200`, `submit_state=cancelled`, `guest_status="Отменён"`. This GET reads the local row and does not call iiko. The order is not created in iiko.

## Step 6

Repeat `POST /yookassa/webhook` with the same body as Step 4, including `"object": { "id": "{yookassa_payment_id}" }`.

Expected: `200`.

Then `GET /me/orders/{order_id}` with `Authorization: Bearer {access_token}`.

Expected: `200`, `submit_state=cancelled`, `guest_status="Отменён"`. The second webhook does not create the order in iiko and does not change the cancelled status.
