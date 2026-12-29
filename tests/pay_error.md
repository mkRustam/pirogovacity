# Pay gateway error

Goal: YooKassa is down or returns an error when `POST /me/orders` uses `payment=online`.

Base URL: `http://127.0.0.1:8000`

This test needs a YooKassa stand-in with non-empty `YOOKASSA_SHOP_ID`, `YOOKASSA_SECRET_KEY`, `YOOKASSA_RETURN_URL`, `IIKO_ONLINE_PAYMENT_TYPE_ID`. Replace answers from `POST https://api.yookassa.ru/v3/payments`. For Step 5 the stand-in must make that create call fail in one of these two ways:

- HTTP error, a non-JSON body, a JSON body that is not an object, or a dropped network. Guest `POST /me/orders` then returns `502` with `detail="yookassa payment request failed"`.
- HTTP `200` with a JSON object that has an empty or missing `id`, or an empty or missing `confirmation.confirmation_url`. Guest `POST /me/orders` then returns `502` with `detail="yookassa payment response is invalid"`.

On the current stand those settings are empty, so this case does not run as a gateway error. The live stand returns `422` `online payment is not available` and does not create the order. That stand check is in `online_off.md`.

On the current stand `SMSRU_API_ID` is empty, so the login code is `0000`.

`{PHONE}` is a phone the API accepts: `+7` and ten digits, or 10 digits, or 11 digits starting with `7` or `8`. Spaces, brackets, and hyphens are allowed.

The place must be open: `POST /me/orders` returns `422` with `detail="place is closed"` when `GET /place` has `open=false`.

Item: `service_id=104138`, `product_id=cb7c6eba-092d-414b-b5c7-305715d61b8a`. JSON requests use `Content-Type: application/json`. Step 5 uses this item. Do not replace it with another dish from the menu.

```mermaid
sequenceDiagram
    participant Tester
    participant GuestAPI as Guest API
    participant YooKassa as YooKassa stand-in

    Tester->>GuestAPI: POST /auth/call {phone: PHONE}
    GuestAPI-->>Tester: 200 phone
    Tester->>GuestAPI: POST /auth/code {phone, code 0000}
    GuestAPI-->>Tester: 200 access_token
    Tester->>GuestAPI: GET /services/104138/menu
    GuestAPI-->>Tester: 200 listed product_id on sale
    Note over Tester: create UUID order_key
    Note over YooKassa: POST /v3/payments fails or returns an invalid body
    Tester->>GuestAPI: POST /me/orders (Bearer, Idempotency-Key order_key)
    GuestAPI->>YooKassa: POST /v3/payments
    YooKassa-->>GuestAPI: error, drop, or invalid body
    GuestAPI-->>Tester: 502 yookassa payment request failed or response is invalid
    Tester->>GuestAPI: GET /me/orders/{order_key} (Bearer access_token)
    GuestAPI-->>Tester: 200 submit_state pending, guest_status null
    Note over YooKassa: POST /v3/payments returns 200 with id and confirmation.confirmation_url
    Tester->>GuestAPI: POST /me/orders same Idempotency-Key order_key
    GuestAPI->>YooKassa: POST /v3/payments
    YooKassa-->>GuestAPI: id, confirmation.confirmation_url
    GuestAPI-->>Tester: 200 id, confirmation_url, payment_expires_at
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

Expected: `200`. Save `access_token`. `token_type` is `bearer`. Every later guest call under `/me` uses `Authorization: Bearer {access_token}`.

## Step 3

`GET /services/104138/menu`

Expected: `200`. Find `product_id=cb7c6eba-092d-414b-b5c7-305715d61b8a`. That dish must be present and `stopped=false`. Keep this `product_id` for Step 5. Do not save a different item.

## Step 4

Create a UUID and save it as `order_key`. This value is the `Idempotency-Key` and becomes the order `id`. The `502` body in Step 5 does not contain `id`, so later reads use `{order_key}`.

## Step 5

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

Expected: `502`. The JSON body has `detail`. If the stand-in failed the create call or dropped the network, `detail` is `yookassa payment request failed`. If the stand-in returned HTTP `200` without a usable `id` or `confirmation.confirmation_url`, `detail` is `yookassa payment response is invalid`.

If this call returns `422` with `detail="online payment is not available"`, the stand-in settings are not loaded. Stop and use `online_off.md`. Do not treat `422` as this gateway-error case.

The order row is saved before the YooKassa call. iiko `deliveries/create` is not called on this step.

## Step 6

`GET /me/orders/{order_key}`

Headers: `Authorization: Bearer {access_token}`

Use `{order_key}` from Step 4. It is the same value as the order `id`.

Expected: `200`, `id={order_key}`, `submit_state=pending`, `guest_status=null`. This GET reads the local unpaid online row and does not call iiko. A `404` with `detail="order not found"` means Step 5 did not save the order.

A repeat of Step 5 with the same `Idempotency-Key` tries to create the payment again, because `yookassa_payment_id` and `confirmation_url` are still empty.

## Step 7

Switch the YooKassa stand-in so `POST /v3/payments` returns HTTP `200` with a non-empty `id` and a non-empty `confirmation.confirmation_url`.

Repeat `POST /me/orders` with the same headers and the same body as Step 5, including `Idempotency-Key: {order_key}`.

Expected: `200`. Save the response field `id` as `order_id`. `order_id` equals `order_key`. Also save `confirmation_url` and `payment_expires_at`. `confirmation_url` equals the stand-in `confirmation.confirmation_url`. The guest body has no `yookassa_payment_id`.

This retry does not create the order in iiko. The order stays unpaid until a later succeeded payment status.
