# Address out of zone

Goal: an address outside the delivery zone cannot be saved, and a delivery order cannot be placed with an `address_id` that is not this guest's saved address.

Base URL: `http://127.0.0.1:8000`

On the current stand `SMSRU_API_ID` is empty, so the login code is `0000`.

`POST /place/delivery` needs no token. Every `/me/...` call uses `Authorization: Bearer {access_token}`.

Choose one phone number and put it in `{PHONE}`. After `POST /auth/call`, use only the normalized `phone` from that response.

Main pin, checked with `POST /place/delivery` on 2026-12-27:
- street: `улица Коркмасова`
- house: `24`
- city: Махачкала
- latitude: `42.9804954`
- longitude: `47.5004094`
- `in_zone`: `false`

Other pins that also returned `in_zone=false` on the same day:
- Махачкала, проспект Имама Шамиля, 20: `42.9779133`, `47.4770462`
- Каспийск, улица Ленина, 1: `42.8897837`, `47.6396141`

In-zone address used later in this test:
- улица Пирогова, 4: `42.9722222`, `47.5063219`
- `in_zone`: `true`

Item for the delivery order in step 6, from `GET /services/104138/menu` on 2026-12-27:
- `service_id`: `104138`
- `product_id`: `cb7c6eba-092d-414b-b5c7-305715d61b8a`
- name: `Банановый кекс`
- `size_id`: `null`
- price: `200.0`
- `stopped`: `false`

```mermaid
sequenceDiagram
    participant Guest
    participant API
    Guest->>API: POST /auth/call {phone: PHONE}
    API-->>Guest: 200 phone
    Guest->>API: POST /auth/code {phone, code: 0000}
    API-->>Guest: 200 access_token
    Guest->>API: POST /place/delivery Korkmasova 24 pin
    API-->>Guest: 200 in_zone=false
    Guest->>API: POST /me/addresses Korkmasova 24
    API-->>Guest: 422 address is outside the delivery zone
    Guest->>API: GET /me/addresses
    API-->>Guest: 200 list without Korkmasova 24
    Guest->>API: POST /me/addresses Pirogova 4
    API-->>Guest: 200 address_id
    Guest->>API: POST /me/orders delivery, address_id=missing_address_id
    API-->>Guest: 404 address not found
    Guest->>API: POST /place/delivery Imam Shamil 20 pin
    API-->>Guest: 200 in_zone=false
    Guest->>API: POST /me/addresses Imam Shamil 20
    API-->>Guest: 422 address is outside the delivery zone
    Guest->>API: POST /place/delivery Kaspiysk Lenina 1 pin
    API-->>Guest: 200 in_zone=false
    Guest->>API: POST /me/addresses Kaspiysk Lenina 1
    API-->>Guest: 422 address is outside the delivery zone
```

## Step 1

`POST /auth/call`

```json
{"phone": "{PHONE}"}
```

Expected: `200`. Save the response field `phone`. Use this saved `phone` in step 2.

## Step 2

`POST /auth/code`

```json
{"phone": "{phone}", "code": "0000"}
```

Expected: `200`, `token_type="bearer"`. Save `access_token`. Every later `/me/...` call uses `Authorization: Bearer {access_token}`.

## Step 3

`POST /place/delivery`

```json
{
  "latitude": 42.9804954,
  "longitude": 47.5004094,
  "dishes_total": 200.0,
  "time": "asap"
}
```

Expected: `200`, `in_zone=false`. Do not save an `address_id` from this call. This pin is only a zone check.

## Step 4

`POST /me/addresses`

Headers: `Authorization: Bearer {access_token}`

```json
{
  "street": "улица Коркмасова",
  "house": "24",
  "latitude": 42.9804954,
  "longitude": 47.5004094
}
```

Expected: `422`, `detail="address is outside the delivery zone"`. This response has no address `id`.

## Step 5

`GET /me/addresses`

Headers: `Authorization: Bearer {access_token}`

Expected: `200`. The body has `limit` 5 and `items`. No object in `items` has `street="улица Коркмасова"` and `house="24"`.

## Step 6

Save a valid address for Pirogova 4.

`POST /me/addresses`

Headers: `Authorization: Bearer {access_token}`

```json
{
  "title": "Пирогова 4",
  "street": "улица Пирогова",
  "house": "4",
  "latitude": 42.9722222,
  "longitude": 47.5063219
}
```

Expected: `200`. Save the response field `id` as `address_id`.

Create a UUID that is not `{address_id}` and save it as `missing_address_id`.
Create a second UUID and save it as `order_key`.

`POST /me/orders`

Headers: `Authorization: Bearer {access_token}`, `Idempotency-Key: {order_key}`

```json
{
  "payment": "on_receipt",
  "fulfillment": "delivery",
  "address_id": "{missing_address_id}",
  "items": [
    {
      "service_id": "104138",
      "product_id": "cb7c6eba-092d-414b-b5c7-305715d61b8a",
      "size_id": null,
      "quantity": 1
    }
  ],
  "time": "asap"
}
```

Use `{missing_address_id}` in `address_id`. Do not put `{address_id}` of Pirogova 4 in this request.

Expected: `404`, `detail="address not found"`.

## Step 7

Repeat the zone check and the save attempt for Imam Shamil 20, then for Kaspiysk Lenina 1. Use the same `access_token`. Both pins returned `in_zone=false` on 2026-12-27. Saving those addresses is expected to return `422`.

Imam Shamil 20, zone check:

`POST /place/delivery`

```json
{
  "latitude": 42.9779133,
  "longitude": 47.4770462,
  "dishes_total": 200.0,
  "time": "asap"
}
```

Expected: `200`, `in_zone=false`.

Imam Shamil 20, save:

`POST /me/addresses`

Headers: `Authorization: Bearer {access_token}`

```json
{
  "street": "проспект Имама Шамиля",
  "house": "20",
  "latitude": 42.9779133,
  "longitude": 47.4770462
}
```

Expected: `422`, `detail="address is outside the delivery zone"`.

Kaspiysk Lenina 1, zone check:

`POST /place/delivery`

```json
{
  "latitude": 42.8897837,
  "longitude": 47.6396141,
  "dishes_total": 200.0,
  "time": "asap"
}
```

Expected: `200`, `in_zone=false`.

Kaspiysk Lenina 1, save:

`POST /me/addresses`

Headers: `Authorization: Bearer {access_token}`

```json
{
  "street": "улица Ленина",
  "house": "1",
  "latitude": 42.8897837,
  "longitude": 47.6396141
}
```

Expected: `422`, `detail="address is outside the delivery zone"`.
