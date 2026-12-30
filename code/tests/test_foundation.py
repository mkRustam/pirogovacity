"""Schema, guest JWT, and the shared iiko POST transport."""

import os
import unittest
import uuid
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace

import httpx
import jwt
from fastapi import HTTPException
from fastapi.security import HTTPAuthorizationCredentials
from pydantic import ValidationError
from sqlalchemy import CheckConstraint, PrimaryKeyConstraint, UniqueConstraint
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine
from sqlalchemy.pool import NullPool

from app.config import Settings
from app.db import Base
from app.deps import get_current_user
from app.iiko import catalog, transport
from app.iiko.errors import IikoError
from app.main import app
from app.me.addresses import router as addresses_router
from app.me.profile import router as profile_router
from app.models import Address, AuthCall, Fulfillment, Order, OrderItem, Payment, SubmitState, User
from app.orders.active import router as active_order_router
from app.orders.create import router as create_order_router
from app.orders.history import router as history_router
from app.auth import router as auth_router
from app.place import router as place_router
from app.tokens import TokenError, issue_access_token, user_id_from_access_token

_SERVER = Path(__file__).resolve().parents[1]
_SECRET = "test-jwt-secret-with-32-bytes-ok"


def _iiko_settings() -> Settings:
    return Settings.model_construct(
        IIKO_BASE_URL="https://api-ru.iiko.services",
        IIKO_APP_ID="app-id-value",
        IIKO_CLIENT_SECRET="client-secret-value",
        IIKO_API_KEY="api-key-value",
        JWT_SECRET=_SECRET,
        DATABASE_URL="postgresql+asyncpg://test:test@localhost:5432/test",
        SMSRU_API_ID="",
    )


class SettingsTests(unittest.TestCase):
    def test_smsru_api_id_defaults_to_empty(self) -> None:
        self.assertEqual(Settings.model_fields["SMSRU_API_ID"].default, "")

    def test_database_url_must_use_asyncpg(self) -> None:
        with self.assertRaises(ValidationError):
            self._settings(DATABASE_URL="postgresql://test:test@localhost:5432/test")

    def test_jwt_secret_must_not_be_blank(self) -> None:
        with self.assertRaises(ValidationError):
            self._settings(JWT_SECRET="  ")

    def _settings(self, **overrides: str) -> Settings:
        values: dict[str, str] = {
            "DATABASE_URL": "postgresql+asyncpg://test:test@localhost:5432/test",
            "JWT_SECRET": _SECRET,
            "IIKO_APP_ID": "app-id",
            "IIKO_CLIENT_SECRET": "client-secret",
            "IIKO_API_KEY": "api-key",
            "SMSRU_API_ID": "",
        }
        values.update(overrides)
        return Settings(_env_file=None, **values)


class SchemaTests(unittest.TestCase):
    def test_tables_and_columns(self) -> None:
        self.assertEqual(
            set(Base.metadata.tables),
            {"users", "auth_calls", "addresses", "orders", "order_items"},
        )
        self.assertEqual(
            _nullability("users"),
            {"id": False, "phone": False, "name": False, "email": False, "created_at": False},
        )
        self.assertEqual(
            _nullability("auth_calls"),
            {
                "id": False,
                "phone": False,
                "code_hash": False,
                "method": False,
                "provider": False,
                "expires_at": False,
                "attempts": False,
                "consumed_at": True,
                "created_at": False,
            },
        )
        self.assertEqual(
            _nullability("addresses"),
            {
                "id": False,
                "user_id": False,
                "title": False,
                "street": False,
                "house": False,
                "apartment": False,
                "entrance": False,
                "floor": False,
                "intercom": False,
                "comment": False,
                "latitude": False,
                "longitude": False,
                "created_at": False,
                "updated_at": False,
            },
        )
        self.assertEqual(
            _nullability("orders"),
            {
                "id": False,
                "user_id": False,
                "fulfillment": False,
                "submit_state": False,
                "guest_status": True,
                "iiko_status": True,
                "correlation_id": True,
                "comment": True,
                "complete_before": True,
                "payment": False,
                "dishes_total": False,
                "delivery_fee": True,
                "yookassa_payment_id": True,
                "yookassa_confirmation_url": True,
                "payment_expires_at": True,
                "refunded": False,
                "title": True,
                "street": True,
                "house": True,
                "apartment": True,
                "entrance": True,
                "floor": True,
                "intercom": True,
                "latitude": True,
                "longitude": True,
                "created_at": False,
            },
        )
        self.assertEqual(
            _nullability("order_items"),
            {
                "id": False,
                "order_id": False,
                "service_id": False,
                "product_id": False,
                "size_id": True,
                "name": False,
                "quantity": False,
                "unit_price": False,
                "image_url": True,
            },
        )

    def test_indexes_and_order_rules(self) -> None:
        phone_uniques = {
            constraint.name
            for constraint in User.__table__.constraints
            if isinstance(constraint, UniqueConstraint)
        }
        self.assertIn("uq_users_phone", phone_uniques)
        self.assertIn("ix_addresses_user_id", {index.name for index in Address.__table__.indexes})
        self.assertIn("ix_orders_user_id_created_at", {index.name for index in Order.__table__.indexes})
        self.assertIn("ix_order_items_order_id", {index.name for index in OrderItem.__table__.indexes})
        self.assertIsNone(Order.__table__.c.id.server_default)
        self.assertIsNotNone(User.__table__.c.id.server_default)
        self.assertEqual(Address.__table__.c.comment.type.length, 200)
        self.assertEqual(Order.__table__.c.comment.type.length, 1000)
        self.assertEqual(Order.__table__.c.dishes_total.type.precision, 12)
        self.assertEqual(Order.__table__.c.dishes_total.type.scale, 2)
        self.assertTrue(Order.__table__.c.delivery_fee.nullable)
        checks = " ".join(
            str(constraint.sqltext)
            for constraint in Order.__table__.constraints
            if isinstance(constraint, CheckConstraint)
        )
        for token in (
            "pickup",
            "delivery",
            "pending",
            "accepted",
            "failed",
            "cancelled",
            "on_receipt",
            "online",
        ):
            self.assertIn(token, checks)
        submit_sql = next(
            str(constraint.sqltext)
            for constraint in Order.__table__.constraints
            if isinstance(constraint, CheckConstraint) and constraint.name == "ck_orders_submit_state"
        )
        payment_sql = next(
            str(constraint.sqltext)
            for constraint in Order.__table__.constraints
            if isinstance(constraint, CheckConstraint) and constraint.name == "ck_orders_payment"
        )
        self.assertIn("cancelled", submit_sql)
        self.assertNotIn("online", submit_sql)
        self.assertIn("online", payment_sql)
        self.assertIn("on_receipt", payment_sql)
        self.assertEqual(
            {fk.ondelete for fk in Address.__table__.foreign_keys},
            {"CASCADE"},
        )
        self.assertEqual(
            {fk.ondelete for fk in Order.__table__.foreign_keys},
            {"RESTRICT"},
        )
        self.assertEqual({fk.column.table.name for fk in Order.__table__.foreign_keys}, {"users"})
        self.assertEqual(
            {fk.ondelete for fk in OrderItem.__table__.foreign_keys},
            {"CASCADE"},
        )
        self.assertEqual(
            {constraint.name for constraint in Address.__table__.foreign_key_constraints},
            {"fk_addresses_user_id_users"},
        )
        self.assertEqual(
            {constraint.name for constraint in Order.__table__.foreign_key_constraints},
            {"fk_orders_user_id_users"},
        )
        self.assertEqual(
            {constraint.name for constraint in OrderItem.__table__.foreign_key_constraints},
            {"fk_order_items_order_id_orders"},
        )
        self.assertEqual(
            {
                constraint.name
                for constraint in Order.__table__.constraints
                if isinstance(constraint, CheckConstraint)
            },
            {"ck_orders_fulfillment", "ck_orders_submit_state", "ck_orders_payment"},
        )
        self.assertEqual(
            {
                constraint.name
                for table in Base.metadata.tables.values()
                for constraint in table.constraints
                if isinstance(constraint, PrimaryKeyConstraint)
            },
            {"pk_users", "pk_auth_calls", "pk_addresses", "pk_orders", "pk_order_items"},
        )
        banned = {"lat", "lon", "coordinates"}
        for table in Base.metadata.tables.values():
            names = {column.name for column in table.columns}
            self.assertTrue(names.isdisjoint(banned))
            if table.name in {"addresses", "orders"}:
                self.assertIn("latitude", names)
                self.assertIn("longitude", names)
            else:
                self.assertTrue(names.isdisjoint({"latitude", "longitude"}))

    def test_code_hash_column_is_not_named_code(self) -> None:
        names = {column.name for column in AuthCall.__table__.columns}
        self.assertNotIn("code", names)
        self.assertIn("code_hash", names)
        self.assertIn("method", names)
        self.assertIn("provider", names)


class TokenTests(unittest.TestCase):
    def test_round_trip_expires_in_seven_days(self) -> None:
        user_id = uuid.uuid4()
        token = issue_access_token(user_id, _SECRET)
        self.assertEqual(user_id_from_access_token(token, _SECRET), user_id)
        payload = jwt.decode(token, _SECRET, algorithms=["HS256"])
        expires_at = datetime.fromtimestamp(payload["exp"], timezone.utc)
        remaining = (expires_at - datetime.now(timezone.utc)).total_seconds()
        self.assertAlmostEqual(remaining, 7 * 24 * 3600, delta=60)

    def test_expired_wrong_secret_and_bad_subject_are_rejected(self) -> None:
        user_id = uuid.uuid4()
        expired = issue_access_token(
            user_id,
            _SECRET,
            now=datetime.now(timezone.utc) - timedelta(days=8),
        )
        with self.assertRaises(TokenError):
            user_id_from_access_token(expired, _SECRET)
        with self.assertRaises(TokenError):
            user_id_from_access_token(issue_access_token(user_id, _SECRET), "another-jwt-secret-with-32-bytes")
        forged = jwt.encode(
            {"sub": "not-a-uuid", "exp": datetime.now(timezone.utc) + timedelta(minutes=5)},
            _SECRET,
            algorithm="HS256",
        )
        with self.assertRaises(TokenError):
            user_id_from_access_token(forged, _SECRET)
        with self.assertRaises(TokenError):
            issue_access_token(user_id, "")


class CurrentUserTests(unittest.IsolatedAsyncioTestCase):
    async def test_missing_or_invalid_bearer_is_401(self) -> None:
        request = _request()
        with self.assertRaises(HTTPException) as missing:
            await get_current_user(request, None, _Users(None))
        self.assertEqual(missing.exception.status_code, 401)
        self.assertEqual(missing.exception.headers["WWW-Authenticate"], "Bearer")

        bad = HTTPAuthorizationCredentials(scheme="Bearer", credentials="not-a-token")
        with self.assertRaises(HTTPException) as invalid:
            await get_current_user(request, bad, _Users(None))
        self.assertEqual(invalid.exception.status_code, 401)

    async def test_valid_bearer_loads_the_guest(self) -> None:
        user = User(id=uuid.uuid4(), phone="+79990001122", name="Аня", email="")
        token = issue_access_token(user.id, _SECRET)
        credentials = HTTPAuthorizationCredentials(scheme="Bearer", credentials=token)
        found = await get_current_user(_request(), credentials, _Users(user))
        self.assertIs(found, user)

    async def test_unknown_guest_is_401(self) -> None:
        token = issue_access_token(uuid.uuid4(), _SECRET)
        credentials = HTTPAuthorizationCredentials(scheme="Bearer", credentials=token)
        with self.assertRaises(HTTPException) as caught:
            await get_current_user(_request(), credentials, _Users(None))
        self.assertEqual(caught.exception.status_code, 401)


class TransportTests(unittest.IsolatedAsyncioTestCase):
    def test_catalog_posts_through_the_shared_transport(self) -> None:
        self.assertIs(catalog._post, transport.post)

    async def test_post_returns_object_and_does_not_retry_401(self) -> None:
        calls: list[str] = []

        def handler(request: httpx.Request) -> httpx.Response:
            calls.append(request.url.path)
            self.assertEqual(request.headers["authorization"], "Bearer token-value")
            if len(calls) == 1:
                return httpx.Response(200, json={"ok": True})
            return httpx.Response(
                401,
                json={"errorDescription": "api-key-value denied", "correlationId": "corr-1"},
            )

        transport_mock = httpx.MockTransport(handler)
        async with httpx.AsyncClient(transport=transport_mock) as client:
            body = await transport.post(client, "token-value", _iiko_settings(), "/api/1/organizations", {})
            self.assertEqual(body, {"ok": True})
            with self.assertRaises(IikoError) as caught:
                await transport.post(client, "token-value", _iiko_settings(), "/api/1/organizations", {})

        self.assertEqual(calls, ["/api/1/organizations", "/api/1/organizations"])
        self.assertEqual(caught.exception.status, 401)
        self.assertEqual(caught.exception.correlation_id, "corr-1")
        self.assertNotIn("api-key-value", caught.exception.message)

    async def test_secret_correlation_id_is_dropped_and_invalid_body_is_502(self) -> None:
        def handler(request: httpx.Request) -> httpx.Response:
            if request.url.path.endswith("/secret"):
                return httpx.Response(
                    401,
                    json={"errorDescription": "denied", "correlationId": "api-key-value"},
                )
            return httpx.Response(200, json=["nope"])

        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            with self.assertRaises(IikoError) as secret:
                await transport.post(client, "token-value", _iiko_settings(), "/api/1/secret", None)
            with self.assertRaises(IikoError) as invalid:
                await transport.post(client, "token-value", _iiko_settings(), "/api/1/organizations", None)

        self.assertEqual(secret.exception.status, 401)
        self.assertIsNone(secret.exception.correlation_id)
        self.assertEqual(invalid.exception.status, 502)

    async def test_network_error_is_502(self) -> None:
        def handler(_request: httpx.Request) -> httpx.Response:
            raise httpx.ConnectError("down")

        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            with self.assertRaises(IikoError) as caught:
                await transport.post(client, "token-value", _iiko_settings(), "/api/1/organizations", {})
        self.assertEqual(caught.exception.status, 502)


def _route_table(router: object) -> set[tuple[tuple[str, ...], str]]:
    return {
        (tuple(sorted(route.methods or [])), route.path)
        for route in router.routes  # type: ignore[attr-defined]
    }


class RouterTests(unittest.TestCase):
    def test_empty_routers_are_included(self) -> None:
        self.assertEqual(place_router.prefix, "/place")
        self.assertEqual(auth_router.prefix, "/auth")
        self.assertEqual(profile_router.prefix, "/me")
        self.assertEqual(addresses_router.prefix, "/me/addresses")
        self.assertEqual(create_order_router.prefix, "/me/orders")
        self.assertEqual(active_order_router.prefix, "/me/orders")
        self.assertEqual(history_router.prefix, "/me/orders")
        self.assertEqual(
            _route_table(place_router),
            {
                (("GET",), "/place"),
                (("GET",), "/place/pickup-points"),
                (("POST",), "/place/delivery"),
                (("GET",), "/place/payment-types"),
            },
        )
        self.assertEqual(
            _route_table(auth_router),
            {
                (("POST",), "/auth/call"),
                (("POST",), "/auth/code"),
            },
        )
        self.assertEqual(
            _route_table(profile_router),
            {
                (("GET",), "/me"),
                (("PATCH",), "/me"),
            },
        )
        self.assertEqual(
            _route_table(addresses_router),
            {
                (("GET",), "/me/addresses"),
                (("POST",), "/me/addresses"),
                (("PATCH",), "/me/addresses/{address_id}"),
                (("DELETE",), "/me/addresses/{address_id}"),
            },
        )
        self.assertEqual(
            _route_table(create_order_router),
            {
                (("POST",), "/me/orders"),
            },
        )
        self.assertEqual(
            _route_table(active_order_router),
            {
                (("GET",), "/me/orders/active"),
                (("GET",), "/me/orders/{order_id}"),
            },
        )
        self.assertEqual(
            _route_table(history_router),
            {
                (("GET",), "/me/orders"),
            },
        )

        source = (_SERVER / "app" / "main.py").read_text()
        for name in (
            "place_router",
            "auth_router",
            "profile_router",
            "addresses_router",
            "create_order_router",
            "active_order_router",
            "history_router",
            "webhook_router",
            "yookassa_webhook_router",
        ):
            self.assertIn(f"app.include_router({name})", source)
        paths = {getattr(route, "path", None) for route in app.routes}
        self.assertIn("/services", paths)
        self.assertIn("/services/{service_id}/menu", paths)
        self.assertIn("/market/menu", paths)
        self.assertNotIn("/menu", paths)

    def test_compose_starts_postgres_and_api(self) -> None:
        text = (_SERVER / "docker-compose.yml").read_text().lower()
        self.assertIn("postgres:16", text)
        self.assertIn("api:", text)
        self.assertIn("alembic upgrade head", (_SERVER / "docker" / "entrypoint.sh").read_text())
        self.assertNotIn("nginx", text)
        self.assertEqual(text.count("image:"), 1)

    def test_migration_module_loads(self) -> None:
        import importlib.util

        path = _SERVER / "alembic" / "versions" / "20261217_0001_guest_tables.py"
        spec = importlib.util.spec_from_file_location("guest_tables", path)
        self.assertIsNotNone(spec)
        assert spec is not None and spec.loader is not None
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        self.assertEqual(module.revision, "20261217_0001")
        self.assertIsNone(module.down_revision)


class PostgresSchemaTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        url = os.environ.get("PIROGOVA_TEST_DATABASE_URL")
        if not url:
            self.skipTest("PIROGOVA_TEST_DATABASE_URL is not set")
        self.engine = create_async_engine(url, poolclass=NullPool)
        async with self.engine.begin() as connection:
            await connection.run_sync(Base.metadata.drop_all)
            await connection.run_sync(Base.metadata.create_all)

    async def asyncTearDown(self) -> None:
        engine = getattr(self, "engine", None)
        if engine is None:
            return
        async with engine.begin() as connection:
            await connection.run_sync(Base.metadata.drop_all)
        await engine.dispose()

    async def test_phone_is_unique(self) -> None:
        async with AsyncSession(self.engine) as session:
            session.add(User(phone="+79990000001"))
            session.add(User(phone="+79990000001"))
            with self.assertRaises(IntegrityError):
                await session.commit()

    async def test_deleted_address_leaves_the_order_copy(self) -> None:
        async with AsyncSession(self.engine, expire_on_commit=False) as session:
            user = User(phone="+79990000002")
            session.add(user)
            await session.flush()
            address = Address(
                user_id=user.id,
                street="Гагарина",
                house="1",
                latitude=42.98,
                longitude=47.50,
            )
            session.add(address)
            await session.flush()
            order = Order(
                id=uuid.uuid4(),
                user_id=user.id,
                fulfillment=Fulfillment.DELIVERY,
                submit_state=SubmitState.PENDING,
                payment=Payment.ON_RECEIPT,
                dishes_total=Decimal("100.00"),
                street=address.street,
                house=address.house,
            )
            session.add(order)
            await session.flush()
            address_id = address.id
            order_id = order.id
            await session.delete(address)
            await session.commit()

        async with AsyncSession(self.engine) as session:
            found = await session.get(Order, order_id)
            self.assertIsNotNone(found)
            assert found is not None
            self.assertEqual(found.street, "Гагарина")
            self.assertEqual(found.house, "1")
            self.assertIsNone(await session.get(Address, address_id))

    async def test_submit_state_can_move_from_pending_to_accepted(self) -> None:
        order_id = uuid.uuid4()
        async with AsyncSession(self.engine, expire_on_commit=False) as session:
            user = User(phone="+79990000003")
            session.add(user)
            await session.flush()
            session.add(
                Order(
                    id=order_id,
                    user_id=user.id,
                    fulfillment=Fulfillment.PICKUP,
                    submit_state=SubmitState.PENDING,
                    payment=Payment.ON_RECEIPT,
                    dishes_total=Decimal("50.00"),
                )
            )
            await session.commit()

        async with AsyncSession(self.engine, expire_on_commit=False) as session:
            found = await session.get(Order, order_id)
            self.assertIsNotNone(found)
            assert found is not None
            found.submit_state = SubmitState.ACCEPTED
            await session.commit()

        async with AsyncSession(self.engine, expire_on_commit=False) as session:
            found = await session.get(Order, order_id)
            self.assertIsNotNone(found)
            assert found is not None
            self.assertEqual(found.submit_state, "accepted")
            found.submit_state = "cancelled"
            await session.commit()

        async with AsyncSession(self.engine, expire_on_commit=False) as session:
            found = await session.get(Order, order_id)
            self.assertIsNotNone(found)
            assert found is not None
            self.assertEqual(found.submit_state, "cancelled")
            found.submit_state = "online"
            with self.assertRaises(IntegrityError):
                await session.commit()
            await session.rollback()


def _nullability(table: str) -> dict[str, bool]:
    return {column.name: column.nullable for column in Base.metadata.tables[table].columns}


def _request() -> SimpleNamespace:
    return SimpleNamespace(app=SimpleNamespace(state=SimpleNamespace(settings=_iiko_settings())))


class _Users:
    def __init__(self, user: User | None) -> None:
        self.user = user

    async def get(self, model: object, ident: object, *_args: object, **_kwargs: object) -> User | None:
        if self.user is not None and model is User and ident == self.user.id:
            return self.user
        return None


if __name__ == "__main__":
    unittest.main()
