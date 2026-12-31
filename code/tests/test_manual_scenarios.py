"""Automated checks for the manual scenarios in ``server/tests``."""

from __future__ import annotations

import unittest
import uuid
from datetime import datetime, timedelta, timezone

from tests.scenario_support import (
    CAFE,
    CAKE,
    GYRO,
    LEMONADE,
    ScenarioStand,
    cake_item,
    lemonade_item,
)

_PICKUP_STATUSES = {
    "Принят",
    "Готовится",
    "Готов к выдаче",
    "Передан курьеру",
    "Выполнен",
    "Отменён",
}
_DELIVERY_STATUSES = {
    "Принят",
    "Готовится",
    "Передан курьеру",
    "Выполнен",
    "Отменён",
}


def _pickup_cash_body() -> dict:
    return {
        "payment": "on_receipt",
        "fulfillment": "pickup",
        "items": [cake_item(size_id=None)],
        "comment": "e2e pickup on_receipt",
        "time": "asap",
    }


def _pickup_online_body() -> dict:
    return {
        "payment": "online",
        "fulfillment": "pickup",
        "items": [cake_item()],
        "time": "asap",
    }


class PickupCashScenario(unittest.IsolatedAsyncioTestCase):
    async def test_pickup_cash(self) -> None:
        async with ScenarioStand() as stand:
            api = stand.client()
            place = await api.get("/place")
            self.assertEqual(place.status_code, 200, place.text)
            self.assertTrue(place.json()["open"])
            self.assertIsInstance(place.json()["slots"], list)

            services = await api.get("/services")
            self.assertEqual(services.status_code, 200, services.text)
            ids = [item["id"] for item in services.json()["items"]]
            self.assertIn(CAFE, ids)

            menu = await api.get(f"/services/{CAFE}/menu")
            self.assertEqual(menu.status_code, 200, menu.text)
            cake = stand.find_menu_item(menu.json(), CAKE)
            self.assertEqual(cake["name"], "Банановый кекс")
            self.assertEqual(cake["sizes"][0]["size_id"], None)
            self.assertEqual(cake["sizes"][0]["price"], 200.0)
            self.assertFalse(cake["stopped"])

            stopped = await api.get(f"/stop-list/{CAKE}")
            self.assertEqual(stopped.status_code, 200, stopped.text)
            self.assertFalse(stopped.json()["stopped"])

            pays = await api.get("/place/payment-types")
            self.assertEqual(pays.status_code, 200, pays.text)
            self.assertEqual(
                [row["payment"] for row in pays.json()["payment_types"]],
                ["on_receipt"],
            )

            phone, token = await stand.login("+79990001001")
            me = await api.get("/me", headers=stand.bearer(token))
            self.assertEqual(me.status_code, 200, me.text)
            self.assertEqual(me.json()["phone"], phone)

            order_key = uuid.uuid4()
            created = await api.post(
                "/me/orders",
                json=_pickup_cash_body(),
                headers=stand.order_headers(token, order_key),
            )
            self.assertEqual(created.status_code, 200, created.text)
            self.assertEqual(created.json(), {"id": str(order_key)})
            self.assertNotIn("confirmation_url", created.json())
            self.assertNotIn("payment_expires_at", created.json())
            order_id = created.json()["id"]
            self.assertEqual(order_id, str(order_key))

            body = None
            for _ in range(5):
                current = await api.get(f"/me/orders/{order_id}", headers=stand.bearer(token))
                self.assertEqual(current.status_code, 200, current.text)
                body = current.json()
                if body["submit_state"] in {"accepted", "failed"}:
                    break
            assert body is not None
            self.assertEqual(body["submit_state"], "accepted")
            self.assertEqual(body["guest_status"], "Принят")
            self.assertEqual(body["fulfillment"], "pickup")
            self.assertEqual(body["dishes_total"], "200.00")
            self.assertIsNone(body["delivery_fee"])
            self.assertEqual(body["total"], "200.00")
            self.assertEqual(len(body["items"]), 1)
            self.assertEqual(body["items"][0]["product_id"], CAKE)
            self.assertEqual(body["items"][0]["quantity"], 1)
            self.assertEqual(body["items"][0]["unit_price"], "200.00")

            later = await api.get(f"/me/orders/{order_id}", headers=stand.bearer(token))
            self.assertEqual(later.status_code, 200, later.text)
            self.assertIn(later.json()["guest_status"], _PICKUP_STATUSES)

            history = await api.get("/me/orders", headers=stand.bearer(token))
            self.assertEqual(history.status_code, 200, history.text)
            self.assertIn("orders", history.json())


class DeliveryCashScenario(unittest.IsolatedAsyncioTestCase):
    async def test_delivery_cash(self) -> None:
        async with ScenarioStand() as stand:
            api = stand.client()
            phone, token = await stand.login("89990001002")
            self.assertEqual(phone, "+79990001002")

            place = await api.get("/place")
            self.assertEqual(place.status_code, 200, place.text)
            self.assertTrue(place.json()["open"])

            menu = await api.get(f"/services/{CAFE}/menu")
            self.assertEqual(menu.status_code, 200, menu.text)
            cake = stand.find_menu_item(menu.json(), CAKE)
            self.assertEqual(cake["name"], "Банановый кекс")
            self.assertEqual(cake["sizes"][0]["price"], 200.0)
            self.assertIsNone(cake["sizes"][0]["size_id"])

            quote = await api.post(
                "/place/delivery",
                json={
                    "latitude": 42.9722222,
                    "longitude": 47.5063219,
                    "dishes_total": 200.0,
                    "time": "asap",
                },
            )
            self.assertEqual(quote.status_code, 200, quote.text)
            self.assertTrue(quote.json()["in_zone"])
            self.assertIsNone(quote.json()["delivery_fee"])
            self.assertEqual(quote.json()["duration_minutes"], 60)

            saved = await api.post(
                "/me/addresses",
                json={
                    "title": "Пирогова 4",
                    "street": "улица Пирогова",
                    "house": "4",
                    "apartment": "1",
                    "entrance": "1",
                    "floor": "2",
                    "intercom": "1",
                    "latitude": 42.9722222,
                    "longitude": 47.5063219,
                },
                headers=stand.bearer(token),
            )
            self.assertEqual(saved.status_code, 200, saved.text)
            address_id = saved.json()["id"]

            listed = await api.get("/me/addresses", headers=stand.bearer(token))
            self.assertEqual(listed.status_code, 200, listed.text)
            self.assertEqual(listed.json()["limit"], 5)
            self.assertIn(address_id, [row["id"] for row in listed.json()["items"]])

            order_key = uuid.uuid4()
            created = await api.post(
                "/me/orders",
                json={
                    "payment": "on_receipt",
                    "fulfillment": "delivery",
                    "address": {
                        "title": "Пирогова 4",
                        "street": "улица Пирогова",
                        "house": "4",
                        "apartment": "1",
                        "entrance": "1",
                        "floor": "2",
                        "intercom": "1",
                        "latitude": 42.9722222,
                        "longitude": 47.5063219,
                    },
                    "items": [cake_item(size_id=None)],
                    "comment": "e2e delivery on_receipt",
                    "time": "asap",
                },
                headers=stand.order_headers(token, order_key),
            )
            self.assertEqual(created.status_code, 200, created.text)
            self.assertEqual(created.json(), {"id": str(order_key)})
            self.assertNotIn("confirmation_url", created.json())
            self.assertNotIn("payment_expires_at", created.json())
            order_id = created.json()["id"]

            body = None
            for _ in range(5):
                current = await api.get(f"/me/orders/{order_id}", headers=stand.bearer(token))
                self.assertEqual(current.status_code, 200, current.text)
                body = current.json()
                if body["submit_state"] in {"accepted", "failed"}:
                    break
            assert body is not None
            self.assertEqual(body["submit_state"], "accepted")
            self.assertEqual(body["guest_status"], "Принят")
            self.assertEqual(body["fulfillment"], "delivery")
            self.assertEqual(body["dishes_total"], "200.00")
            self.assertIsNone(body["delivery_fee"])
            self.assertEqual(body["total"], body["dishes_total"])

            extra = await api.get(f"/me/orders/{order_id}", headers=stand.bearer(token))
            self.assertEqual(extra.status_code, 200, extra.text)
            self.assertEqual(extra.json()["id"], order_id)
            self.assertEqual(extra.json()["submit_state"], "accepted")
            self.assertIn(extra.json()["guest_status"], _DELIVERY_STATUSES)


class PickupOnlineScenario(unittest.IsolatedAsyncioTestCase):
    async def test_pickup_online(self) -> None:
        async with ScenarioStand(online=True) as stand:
            api = stand.client()
            place = await api.get("/place")
            self.assertEqual(place.status_code, 200, place.text)
            self.assertTrue(place.json()["open"])

            menu = await api.get(f"/services/{CAFE}/menu")
            self.assertEqual(menu.status_code, 200, menu.text)
            cake = stand.find_menu_item(menu.json(), CAKE)
            self.assertFalse(cake["stopped"])
            self.assertEqual(cake["sizes"][0]["price"], 200.0)

            stopped = await api.get(f"/stop-list/{CAKE}")
            self.assertEqual(stopped.status_code, 200, stopped.text)
            self.assertFalse(stopped.json()["stopped"])

            pays = await api.get("/place/payment-types")
            self.assertEqual(pays.status_code, 200, pays.text)
            self.assertEqual(
                [row["payment"] for row in pays.json()["payment_types"]],
                ["on_receipt", "online"],
            )

            _phone, token = await stand.login("+79990001003")
            order_key = uuid.uuid4()
            created = await api.post(
                "/me/orders",
                json=_pickup_online_body(),
                headers=stand.order_headers(token, order_key),
            )
            self.assertEqual(created.status_code, 200, created.text)
            payload = created.json()
            self.assertEqual(payload["id"], str(order_key))
            self.assertEqual(payload["confirmation_url"], "https://yoomoney.example/pay")
            self.assertIn("payment_expires_at", payload)
            self.assertNotIn("yookassa_payment_id", payload)
            self.assertEqual(len(stand.yoo.creates()), 1)
            create_body = stand.yoo.creates()[0]
            assert create_body is not None
            self.assertEqual(create_body["amount"], {"value": "200.00", "currency": "RUB"})
            payment_id = next(iter(stand.yoo.payments))
            self.assertEqual(stand.iiko.creates(), [])

            pending = await api.get(f"/me/orders/{payload['id']}", headers=stand.bearer(token))
            self.assertEqual(pending.status_code, 200, pending.text)
            self.assertEqual(pending.json()["submit_state"], "pending")
            self.assertIsNone(pending.json()["guest_status"])

            stand.yoo.status = "succeeded"
            webhook = await api.post(
                "/yookassa/webhook",
                json={"event": "payment.succeeded", "object": {"id": payment_id}},
            )
            self.assertEqual(webhook.status_code, 200, webhook.text)

            body = None
            for _ in range(5):
                current = await api.get(f"/me/orders/{payload['id']}", headers=stand.bearer(token))
                self.assertEqual(current.status_code, 200, current.text)
                body = current.json()
                if body["submit_state"] == "accepted" and body["guest_status"] == "Оплачен":
                    break
            assert body is not None
            self.assertEqual(body["submit_state"], "accepted")
            self.assertEqual(body["guest_status"], "Оплачен")

            again = await api.post(
                "/me/orders",
                json=_pickup_online_body(),
                headers=stand.order_headers(token, order_key),
            )
            self.assertEqual(again.status_code, 200, again.text)
            self.assertEqual(again.json()["id"], payload["id"])
            self.assertEqual(again.json()["confirmation_url"], payload["confirmation_url"])
            self.assertEqual(len(stand.yoo.creates()), 1)


class DeliveryOnlineScenario(unittest.IsolatedAsyncioTestCase):
    async def test_delivery_online(self) -> None:
        async with ScenarioStand(online=True) as stand:
            api = stand.client()
            _phone, token = await stand.login("+79990001004")

            quote = await api.post(
                "/place/delivery",
                json={
                    "latitude": 42.9720885,
                    "longitude": 47.5065288,
                    "dishes_total": 200.0,
                    "time": "asap",
                },
            )
            self.assertEqual(quote.status_code, 200, quote.text)
            self.assertTrue(quote.json()["in_zone"])
            self.assertIsNone(quote.json()["delivery_fee"])
            self.assertEqual(quote.json()["duration_minutes"], 60)

            saved = await api.post(
                "/me/addresses",
                json={
                    "title": "Пирогова 8",
                    "street": "улица Пирогова",
                    "house": "8",
                    "latitude": 42.9720885,
                    "longitude": 47.5065288,
                },
                headers=stand.bearer(token),
            )
            self.assertEqual(saved.status_code, 200, saved.text)
            self.assertNotIn("address_id", saved.json())

            order_key = uuid.uuid4()
            created = await api.post(
                "/me/orders",
                json={
                    "payment": "online",
                    "fulfillment": "delivery",
                    "address": {
                        "title": "Пирогова 8",
                        "street": "улица Пирогова",
                        "house": "8",
                        "latitude": 42.9720885,
                        "longitude": 47.5065288,
                    },
                    "items": [cake_item()],
                    "time": "asap",
                },
                headers=stand.order_headers(token, order_key),
            )
            self.assertEqual(created.status_code, 200, created.text)
            payload = created.json()
            self.assertEqual(payload["id"], str(order_key))
            self.assertEqual(payload["confirmation_url"], "https://yoomoney.example/pay")
            self.assertIn("payment_expires_at", payload)
            self.assertNotIn("yookassa_payment_id", payload)
            self.assertEqual(len(stand.yoo.creates()), 1)
            create_body = stand.yoo.creates()[0]
            assert create_body is not None
            self.assertEqual(create_body["amount"], {"value": "200.00", "currency": "RUB"})
            payment_id = next(iter(stand.yoo.payments))
            self.assertEqual(stand.iiko.creates(), [])

            pending = await api.get(f"/me/orders/{payload['id']}", headers=stand.bearer(token))
            self.assertEqual(pending.status_code, 200, pending.text)
            self.assertEqual(pending.json()["submit_state"], "pending")
            self.assertIsNone(pending.json()["guest_status"])

            stand.yoo.status = "succeeded"
            webhook = await api.post(
                "/yookassa/webhook",
                json={"object": {"id": payment_id}},
            )
            self.assertEqual(webhook.status_code, 200, webhook.text)

            body = None
            for _ in range(5):
                current = await api.get(f"/me/orders/{payload['id']}", headers=stand.bearer(token))
                self.assertEqual(current.status_code, 200, current.text)
                body = current.json()
                if body["submit_state"] == "accepted" and body["guest_status"] == "Оплачен":
                    break
            assert body is not None
            self.assertEqual(body["fulfillment"], "delivery")
            self.assertEqual(body["guest_status"], "Оплачен")


class EmptyCartScenario(unittest.IsolatedAsyncioTestCase):
    async def test_empty_cart(self) -> None:
        async with ScenarioStand() as stand:
            api = stand.client()
            _phone, token = await stand.login("+79990001005")
            menu = await api.get(f"/services/{CAFE}/menu")
            self.assertEqual(menu.status_code, 200, menu.text)

            order_key = uuid.uuid4()
            created = await api.post(
                "/me/orders",
                json={
                    "payment": "on_receipt",
                    "fulfillment": "pickup",
                    "items": [],
                    "time": "asap",
                },
                headers=stand.order_headers(token, order_key),
            )
            self.assertEqual(created.status_code, 422, created.text)
            detail = created.json()["detail"]
            self.assertTrue(
                any(
                    item.get("loc") == ["body", "items"]
                    and item.get("type") == "too_short"
                    and item.get("msg") == "List should have at least 1 item after validation, not 0"
                    for item in detail
                ),
                detail,
            )
            self.assertEqual(stand.store.orders, {})

            missing = await api.get(f"/me/orders/{order_key}", headers=stand.bearer(token))
            self.assertEqual(missing.status_code, 404, missing.text)
            self.assertEqual(missing.json()["detail"], "order not found")


class StopListScenario(unittest.IsolatedAsyncioTestCase):
    async def test_stop_list(self) -> None:
        async with ScenarioStand() as stand:
            api = stand.client()
            _phone, token = await stand.login("+79990001006")

            place = await api.get("/place")
            self.assertEqual(place.status_code, 200, place.text)
            self.assertTrue(place.json()["open"])

            menu = await api.get(f"/services/{GYRO}/menu")
            self.assertEqual(menu.status_code, 200, menu.text)
            dish = stand.find_menu_item(menu.json(), LEMONADE)
            self.assertEqual(dish["name"], "Грушевый лимонад")
            self.assertTrue(dish["stopped"])

            one = await api.get(f"/stop-list/{LEMONADE}")
            self.assertEqual(one.status_code, 200, one.text)
            self.assertEqual(one.json()["product_id"], LEMONADE)
            self.assertTrue(one.json()["in_stop_list"])
            self.assertTrue(one.json()["stopped"])

            checked = await api.post(
                "/stop-list/check",
                json={"items": [{"product_id": LEMONADE}]},
            )
            self.assertEqual(checked.status_code, 200, checked.text)
            self.assertEqual(len(checked.json()["items"]), 1)
            self.assertEqual(checked.json()["items"][0]["product_id"], LEMONADE)
            self.assertTrue(checked.json()["items"][0]["in_stop_list"])
            self.assertTrue(checked.json()["items"][0]["stopped"])

            order_key = uuid.uuid4()
            created = await api.post(
                "/me/orders",
                json={
                    "payment": "on_receipt",
                    "fulfillment": "pickup",
                    "items": [lemonade_item()],
                    "time": "asap",
                },
                headers=stand.order_headers(token, order_key),
            )
            self.assertEqual(created.status_code, 409, created.text)
            self.assertEqual(created.json()["detail"], "item is in the stop list")
            self.assertEqual(stand.store.orders, {})

            missing = await api.get(f"/me/orders/{order_key}", headers=stand.bearer(token))
            self.assertEqual(missing.status_code, 404, missing.text)
            self.assertEqual(missing.json()["detail"], "order not found")


class FarAddressScenario(unittest.IsolatedAsyncioTestCase):
    async def test_far_address(self) -> None:
        async with ScenarioStand() as stand:
            api = stand.client()
            _phone, token = await stand.login("+79990001007")

            quote = await api.post(
                "/place/delivery",
                json={
                    "latitude": 42.9804954,
                    "longitude": 47.5004094,
                    "dishes_total": 200.0,
                    "time": "asap",
                },
            )
            self.assertEqual(quote.status_code, 200, quote.text)
            self.assertFalse(quote.json()["in_zone"])

            rejected = await api.post(
                "/me/addresses",
                json={
                    "street": "улица Коркмасова",
                    "house": "24",
                    "latitude": 42.9804954,
                    "longitude": 47.5004094,
                },
                headers=stand.bearer(token),
            )
            self.assertEqual(rejected.status_code, 422, rejected.text)
            self.assertEqual(rejected.json()["detail"], "address is outside the delivery zone")
            self.assertNotIn("id", rejected.json())

            listed = await api.get("/me/addresses", headers=stand.bearer(token))
            self.assertEqual(listed.status_code, 200, listed.text)
            self.assertFalse(
                any(
                    row.get("street") == "улица Коркмасова" and row.get("house") == "24"
                    for row in listed.json()["items"]
                )
            )

            saved = await api.post(
                "/me/addresses",
                json={
                    "title": "Пирогова 4",
                    "street": "улица Пирогова",
                    "house": "4",
                    "latitude": 42.9722222,
                    "longitude": 47.5063219,
                },
                headers=stand.bearer(token),
            )
            self.assertEqual(saved.status_code, 200, saved.text)
            order_key = uuid.uuid4()
            created = await api.post(
                "/me/orders",
                json={
                    "payment": "on_receipt",
                    "fulfillment": "delivery",
                    "address": {
                        "street": "улица Коркмасова",
                        "house": "24",
                        "latitude": 42.9804954,
                        "longitude": 47.5004094,
                    },
                    "items": [cake_item(size_id=None)],
                    "time": "asap",
                },
                headers=stand.order_headers(token, order_key),
            )
            self.assertEqual(created.status_code, 422, created.text)
            self.assertEqual(created.json()["detail"], "address is outside the delivery zone")

            shamil = await api.post(
                "/place/delivery",
                json={
                    "latitude": 42.9779133,
                    "longitude": 47.4770462,
                    "dishes_total": 200.0,
                    "time": "asap",
                },
            )
            self.assertEqual(shamil.status_code, 200, shamil.text)
            self.assertFalse(shamil.json()["in_zone"])
            shamil_save = await api.post(
                "/me/addresses",
                json={
                    "street": "проспект Имама Шамиля",
                    "house": "20",
                    "latitude": 42.9779133,
                    "longitude": 47.4770462,
                },
                headers=stand.bearer(token),
            )
            self.assertEqual(shamil_save.status_code, 422, shamil_save.text)
            self.assertEqual(shamil_save.json()["detail"], "address is outside the delivery zone")

            kaspiysk = await api.post(
                "/place/delivery",
                json={
                    "latitude": 42.8897837,
                    "longitude": 47.6396141,
                    "dishes_total": 200.0,
                    "time": "asap",
                },
            )
            self.assertEqual(kaspiysk.status_code, 200, kaspiysk.text)
            self.assertFalse(kaspiysk.json()["in_zone"])
            kaspiysk_save = await api.post(
                "/me/addresses",
                json={
                    "street": "улица Ленина",
                    "house": "1",
                    "latitude": 42.8897837,
                    "longitude": 47.6396141,
                },
                headers=stand.bearer(token),
            )
            self.assertEqual(kaspiysk_save.status_code, 422, kaspiysk_save.text)
            self.assertEqual(kaspiysk_save.json()["detail"], "address is outside the delivery zone")


class OtherOrderScenario(unittest.IsolatedAsyncioTestCase):
    async def test_other_order(self) -> None:
        async with ScenarioStand() as stand:
            api = stand.client()
            place = await api.get("/place")
            self.assertEqual(place.status_code, 200, place.text)
            self.assertTrue(place.json()["open"])
            self.assertIsInstance(place.json()["slots"], list)

            services = await api.get("/services")
            self.assertEqual(services.status_code, 200, services.text)
            ids = [item["id"] for item in services.json()["items"]]
            self.assertIn(CAFE, ids)

            menu = await api.get(f"/services/{CAFE}/menu")
            self.assertEqual(menu.status_code, 200, menu.text)
            cake = stand.find_menu_item(menu.json(), CAKE)
            self.assertEqual(cake["name"], "Банановый кекс")
            self.assertEqual(cake["sizes"][0]["size_id"], None)
            self.assertEqual(cake["sizes"][0]["price"], 200.0)
            self.assertFalse(cake["stopped"])

            stopped = await api.get(f"/stop-list/{CAKE}")
            self.assertEqual(stopped.status_code, 200, stopped.text)
            self.assertFalse(stopped.json()["stopped"])

            pays = await api.get("/place/payment-types")
            self.assertEqual(pays.status_code, 200, pays.text)
            self.assertEqual(
                [row["payment"] for row in pays.json()["payment_types"]],
                ["on_receipt"],
            )

            phone_a, token_a = await stand.login("+79990001008")
            me = await api.get("/me", headers=stand.bearer(token_a))
            self.assertEqual(me.status_code, 200, me.text)
            self.assertEqual(me.json()["phone"], phone_a)

            order_key = uuid.uuid4()
            created = await api.post(
                "/me/orders",
                json=_pickup_cash_body(),
                headers=stand.order_headers(token_a, order_key),
            )
            self.assertEqual(created.status_code, 200, created.text)
            self.assertEqual(created.json(), {"id": str(order_key)})
            self.assertNotIn("confirmation_url", created.json())
            self.assertNotIn("payment_expires_at", created.json())
            order_id = created.json()["id"]
            self.assertEqual(order_id, str(order_key))

            body = None
            for _ in range(5):
                current = await api.get(f"/me/orders/{order_id}", headers=stand.bearer(token_a))
                self.assertEqual(current.status_code, 200, current.text)
                body = current.json()
                if body["submit_state"] in {"accepted", "failed"}:
                    break
            assert body is not None
            self.assertEqual(body["submit_state"], "accepted")
            self.assertEqual(body["guest_status"], "Принят")
            self.assertEqual(body["fulfillment"], "pickup")
            self.assertEqual(body["dishes_total"], "200.00")
            self.assertIsNone(body["delivery_fee"])
            self.assertEqual(body["total"], "200.00")
            self.assertEqual(len(body["items"]), 1)
            self.assertEqual(body["items"][0]["product_id"], CAKE)
            self.assertEqual(body["items"][0]["quantity"], 1)
            self.assertEqual(body["items"][0]["unit_price"], "200.00")

            later = await api.get(f"/me/orders/{order_id}", headers=stand.bearer(token_a))
            self.assertEqual(later.status_code, 200, later.text)
            self.assertIn(later.json()["guest_status"], _PICKUP_STATUSES)

            history = await api.get("/me/orders", headers=stand.bearer(token_a))
            self.assertEqual(history.status_code, 200, history.text)
            self.assertIn("orders", history.json())

            _phone_b, token_b = await stand.login("+79990001009")
            foreign = await api.get(f"/me/orders/{order_id}", headers=stand.bearer(token_b))
            self.assertEqual(foreign.status_code, 404, foreign.text)
            self.assertEqual(foreign.json()["detail"], "order not found")

            owned = await api.get(f"/me/orders/{order_id}", headers=stand.bearer(token_a))
            self.assertEqual(owned.status_code, 200, owned.text)
            self.assertEqual(owned.json()["id"], order_id)
            submit_state = owned.json()["submit_state"]
            guest_status = owned.json()["guest_status"]

            patched = await api.patch(
                f"/me/orders/{order_id}",
                json={"guest_status": "Готовится"},
                headers=stand.bearer(token_b),
            )
            self.assertEqual(patched.status_code, 405, patched.text)
            self.assertEqual(patched.json()["detail"], "Method Not Allowed")

            after_patch = await api.get(f"/me/orders/{order_id}", headers=stand.bearer(token_a))
            self.assertEqual(after_patch.status_code, 200, after_patch.text)
            self.assertEqual(after_patch.json()["id"], order_id)
            self.assertEqual(after_patch.json()["submit_state"], submit_state)
            self.assertEqual(after_patch.json()["guest_status"], guest_status)

            reused = await api.post(
                "/me/orders",
                json={
                    "payment": "on_receipt",
                    "fulfillment": "pickup",
                    "items": [cake_item(size_id=None)],
                    "comment": "e2e other guest same key",
                    "time": "asap",
                },
                headers=stand.order_headers(token_b, order_key),
            )
            self.assertEqual(reused.status_code, 404, reused.text)
            self.assertEqual(reused.json()["detail"], "order not found")
            self.assertNotIn("id", reused.json())
            self.assertNotIn("confirmation_url", reused.json())

            still_hidden = await api.get(f"/me/orders/{order_id}", headers=stand.bearer(token_b))
            self.assertEqual(still_hidden.status_code, 404, still_hidden.text)
            self.assertEqual(still_hidden.json()["detail"], "order not found")

            still_owned = await api.get(f"/me/orders/{order_id}", headers=stand.bearer(token_a))
            self.assertEqual(still_owned.status_code, 200, still_owned.text)
            self.assertEqual(still_owned.json()["id"], order_id)
            self.assertEqual(stand.store.orders[order_key].comment, "e2e pickup on_receipt")


class NoLoginScenario(unittest.IsolatedAsyncioTestCase):
    async def test_no_login(self) -> None:
        async with ScenarioStand() as stand:
            api = stand.client()
            guest_key = uuid.uuid4()
            denied = await api.post(
                "/me/orders",
                json={
                    "payment": "on_receipt",
                    "fulfillment": "pickup",
                    "items": [cake_item()],
                    "time": "asap",
                },
                headers={"Idempotency-Key": str(guest_key)},
            )
            self.assertEqual(denied.status_code, 401, denied.text)
            self.assertEqual(denied.json(), {"detail": "authorization bearer token is required"})
            self.assertEqual(denied.headers.get("www-authenticate"), "Bearer")

            _phone, token = await stand.login("+79990001010")
            order_key = uuid.uuid4()
            self.assertNotEqual(order_key, guest_key)
            first = await api.post(
                "/me/orders",
                json={
                    "payment": "on_receipt",
                    "fulfillment": "pickup",
                    "items": [cake_item()],
                    "comment": "first comment",
                    "time": "asap",
                },
                headers=stand.order_headers(token, order_key),
            )
            self.assertEqual(first.status_code, 200, first.text)
            self.assertEqual(first.json(), {"id": str(order_key)})
            self.assertNotIn("confirmation_url", first.json())
            self.assertNotIn("payment_expires_at", first.json())

            second = await api.post(
                "/me/orders",
                json={
                    "payment": "on_receipt",
                    "fulfillment": "pickup",
                    "items": [cake_item()],
                    "comment": "second comment",
                    "time": "asap",
                },
                headers=stand.order_headers(token, order_key),
            )
            self.assertEqual(second.status_code, 200, second.text)
            self.assertEqual(second.json(), {"id": str(order_key)})
            self.assertEqual(len(stand.store.orders), 1)
            self.assertEqual(stand.store.orders[order_key].comment, "first comment")
            self.assertEqual(len(stand.iiko.creates()), 1)


class OnlineOffScenario(unittest.IsolatedAsyncioTestCase):
    async def test_online_off(self) -> None:
        async with ScenarioStand(online=False) as stand:
            api = stand.client()
            _phone, token = await stand.login("+79990001011")
            online_key = uuid.uuid4()
            rejected = await api.post(
                "/me/orders",
                json=_pickup_online_body(),
                headers=stand.order_headers(token, online_key),
            )
            self.assertEqual(rejected.status_code, 422, rejected.text)
            self.assertEqual(rejected.json(), {"detail": "online payment is not available"})

            missing = await api.get(f"/me/orders/{online_key}", headers=stand.bearer(token))
            self.assertEqual(missing.status_code, 404, missing.text)
            self.assertEqual(missing.json(), {"detail": "order not found"})

            cash_key = uuid.uuid4()
            created = await api.post(
                "/me/orders",
                json={
                    "payment": "on_receipt",
                    "fulfillment": "pickup",
                    "items": [cake_item()],
                    "time": "asap",
                },
                headers=stand.order_headers(token, cash_key),
            )
            self.assertEqual(created.status_code, 200, created.text)
            self.assertEqual(created.json(), {"id": str(cash_key)})
            self.assertNotIn("confirmation_url", created.json())
            self.assertNotIn("payment_expires_at", created.json())


class PayAgainScenario(unittest.IsolatedAsyncioTestCase):
    async def test_pay_again(self) -> None:
        async with ScenarioStand(online=True) as stand:
            api = stand.client()
            _phone, token = await stand.login("+79990001012")
            order_key = uuid.uuid4()
            created = await api.post(
                "/me/orders",
                json=_pickup_online_body(),
                headers=stand.order_headers(token, order_key),
            )
            self.assertEqual(created.status_code, 200, created.text)
            order_id = created.json()["id"]
            confirmation_url = created.json()["confirmation_url"]
            payment_id = next(iter(stand.yoo.payments))
            stand.yoo.status = "succeeded"
            webhook = await api.post(
                "/yookassa/webhook",
                json={"event": "payment.succeeded", "object": {"id": payment_id}},
            )
            self.assertEqual(webhook.status_code, 200, webhook.text)
            paid = None
            for _ in range(5):
                current = await api.get(f"/me/orders/{order_id}", headers=stand.bearer(token))
                self.assertEqual(current.status_code, 200, current.text)
                paid = current.json()
                if paid["submit_state"] == "accepted" and paid["guest_status"] == "Оплачен":
                    break
            assert paid is not None
            self.assertEqual(paid["guest_status"], "Оплачен")
            creates_after_pay = len(stand.iiko.creates())
            self.assertEqual(creates_after_pay, 1)
            payments_after_pay = len(stand.yoo.creates())

            repeated = await api.post(
                "/me/orders",
                json=_pickup_online_body(),
                headers=stand.order_headers(token, order_key),
            )
            self.assertEqual(repeated.status_code, 200, repeated.text)
            self.assertEqual(repeated.json()["id"], order_id)
            self.assertEqual(repeated.json()["confirmation_url"], confirmation_url)
            self.assertEqual(len(stand.yoo.creates()), payments_after_pay)
            self.assertEqual(len(stand.iiko.creates()), creates_after_pay)

            again = await api.post(
                "/yookassa/webhook",
                json={"object": {"id": payment_id}},
            )
            self.assertEqual(again.status_code, 200, again.text)
            self.assertEqual(len(stand.iiko.creates()), 1)

            current = await api.get(f"/me/orders/{order_id}", headers=stand.bearer(token))
            self.assertEqual(current.status_code, 200, current.text)
            self.assertEqual(current.json()["id"], order_id)
            self.assertEqual(current.json()["submit_state"], "accepted")
            self.assertIsNotNone(current.json()["guest_status"])
            self.assertEqual(current.json()["guest_status"], "Оплачен")
            self.assertNotEqual(current.json()["submit_state"], "pending")


class NoPayScenario(unittest.IsolatedAsyncioTestCase):
    async def test_no_pay(self) -> None:
        async with ScenarioStand(online=True) as stand:
            api = stand.client()
            _phone, token = await stand.login("+79990001013")
            order_key = uuid.uuid4()
            created = await api.post(
                "/me/orders",
                json=_pickup_online_body(),
                headers=stand.order_headers(token, order_key),
            )
            self.assertEqual(created.status_code, 200, created.text)
            payload = created.json()
            self.assertEqual(payload["id"], str(order_key))
            self.assertIn("payment_expires_at", payload)
            self.assertIn("confirmation_url", payload)
            payment_id = next(iter(stand.yoo.payments))
            self.assertEqual(stand.iiko.creates(), [])

            expires_at = datetime.fromisoformat(payload["payment_expires_at"])
            if expires_at.tzinfo is None:
                expires_at = expires_at.replace(tzinfo=timezone.utc)
            remaining = expires_at - datetime.now(timezone.utc)
            self.assertGreater(remaining, timedelta(minutes=14, seconds=50))
            self.assertLessEqual(remaining, timedelta(minutes=15, seconds=5))

            pending = await api.get(f"/me/orders/{payload['id']}", headers=stand.bearer(token))
            self.assertEqual(pending.status_code, 200, pending.text)
            self.assertEqual(pending.json()["id"], payload["id"])
            self.assertEqual(pending.json()["submit_state"], "pending")
            self.assertIsNone(pending.json()["guest_status"])

            history = await api.get("/me/orders", headers=stand.bearer(token))
            self.assertEqual(history.status_code, 200, history.text)
            self.assertFalse(any(row["id"] == payload["id"] for row in history.json()["orders"]))

            stand.yoo.status = "pending"
            order = stand.store.orders[order_key]
            expires = order.payment_expires_at
            assert expires is not None
            self.assertEqual(expires, order.created_at + timedelta(minutes=15))
            await stand.expire_due(now=expires - timedelta(seconds=1))

            still_open = await api.get(f"/me/orders/{payload['id']}", headers=stand.bearer(token))
            self.assertEqual(still_open.status_code, 200, still_open.text)
            self.assertEqual(still_open.json()["submit_state"], "pending")
            self.assertIsNone(still_open.json()["guest_status"])
            self.assertEqual(stand.yoo.gets(), [])

            await stand.expire_due(now=expires + timedelta(seconds=1))

            cancelled = await api.get(f"/me/orders/{payload['id']}", headers=stand.bearer(token))
            self.assertEqual(cancelled.status_code, 200, cancelled.text)
            self.assertEqual(cancelled.json()["submit_state"], "cancelled")
            self.assertEqual(cancelled.json()["guest_status"], "Отменён")
            self.assertEqual(stand.iiko.creates(), [])

            listed = await api.get("/me/orders", headers=stand.bearer(token))
            self.assertEqual(listed.status_code, 200, listed.text)
            rows = [row for row in listed.json()["orders"] if row["id"] == payload["id"]]
            self.assertEqual(len(rows), 1)
            self.assertEqual(rows[0]["status"], "Отменён")

            self.assertTrue(any(path.endswith(payment_id) for path in stand.yoo.gets()))
            self.assertEqual(stand.yoo.refunds(), [])


class PayErrorScenario(unittest.IsolatedAsyncioTestCase):
    async def _run_pay_error(self, *, create_mode: str, detail: str, phone: str) -> None:
        async with ScenarioStand(online=True) as stand:
            api = stand.client()
            _phone, token = await stand.login(phone)
            menu = await api.get(f"/services/{CAFE}/menu")
            self.assertEqual(menu.status_code, 200, menu.text)
            cake = stand.find_menu_item(menu.json(), CAKE)
            self.assertFalse(cake["stopped"])

            order_key = uuid.uuid4()
            stand.yoo.create_mode = create_mode
            failed = await api.post(
                "/me/orders",
                json=_pickup_online_body(),
                headers=stand.order_headers(token, order_key),
            )
            self.assertEqual(failed.status_code, 502, failed.text)
            self.assertEqual(failed.json()["detail"], detail)
            self.assertEqual(stand.iiko.creates(), [])

            pending = await api.get(f"/me/orders/{order_key}", headers=stand.bearer(token))
            self.assertEqual(pending.status_code, 200, pending.text)
            self.assertEqual(pending.json()["id"], str(order_key))
            self.assertEqual(pending.json()["submit_state"], "pending")
            self.assertIsNone(pending.json()["guest_status"])

            stand.yoo.create_mode = "ok"
            retried = await api.post(
                "/me/orders",
                json=_pickup_online_body(),
                headers=stand.order_headers(token, order_key),
            )
            self.assertEqual(retried.status_code, 200, retried.text)
            self.assertEqual(retried.json()["id"], str(order_key))
            self.assertEqual(retried.json()["confirmation_url"], "https://yoomoney.example/pay")
            self.assertIn("payment_expires_at", retried.json())
            self.assertNotIn("yookassa_payment_id", retried.json())
            self.assertEqual(stand.iiko.creates(), [])
            self.assertEqual(len(stand.yoo.creates()), 2)

    async def test_pay_error_request_failed(self) -> None:
        await self._run_pay_error(
            create_mode="http",
            detail="yookassa payment request failed",
            phone="+79990001014",
        )

    async def test_pay_error_invalid_response(self) -> None:
        await self._run_pay_error(
            create_mode="invalid",
            detail="yookassa payment response is invalid",
            phone="+79990001016",
        )


class PayFailScenario(unittest.IsolatedAsyncioTestCase):
    async def test_pay_fail(self) -> None:
        async with ScenarioStand(online=True) as stand:
            api = stand.client()
            _phone, token = await stand.login("+79990001015")
            order_key = uuid.uuid4()
            created = await api.post(
                "/me/orders",
                json=_pickup_online_body(),
                headers=stand.order_headers(token, order_key),
            )
            self.assertEqual(created.status_code, 200, created.text)
            order_id = created.json()["id"]
            self.assertEqual(order_id, str(order_key))
            self.assertIn("confirmation_url", created.json())
            self.assertIn("payment_expires_at", created.json())
            self.assertNotIn("yookassa_payment_id", created.json())
            payment_id = next(iter(stand.yoo.payments))
            self.assertEqual(stand.iiko.creates(), [])

            stand.yoo.status = "canceled"
            webhook = await api.post(
                "/yookassa/webhook",
                json={"event": "payment.canceled", "object": {"id": payment_id}},
            )
            self.assertEqual(webhook.status_code, 200, webhook.text)

            cancelled = await api.get(f"/me/orders/{order_id}", headers=stand.bearer(token))
            self.assertEqual(cancelled.status_code, 200, cancelled.text)
            self.assertEqual(cancelled.json()["submit_state"], "cancelled")
            self.assertEqual(cancelled.json()["guest_status"], "Отменён")
            self.assertEqual(stand.iiko.creates(), [])

            again = await api.post(
                "/yookassa/webhook",
                json={"event": "payment.canceled", "object": {"id": payment_id}},
            )
            self.assertEqual(again.status_code, 200, again.text)
            still = await api.get(f"/me/orders/{order_id}", headers=stand.bearer(token))
            self.assertEqual(still.status_code, 200, still.text)
            self.assertEqual(still.json()["submit_state"], "cancelled")
            self.assertEqual(still.json()["guest_status"], "Отменён")
            self.assertEqual(stand.iiko.creates(), [])


if __name__ == "__main__":
    unittest.main()
