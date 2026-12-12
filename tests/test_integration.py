from uuid import uuid4

import pytest
from httpx import ASGITransport, AsyncClient
from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncSession

from app.main import app
from app.core.config import settings
from app.db.session import engine, get_db
from app.models.user import User, UserRole
from app.models.address import Address
from app.models.offer import Offer, OfferStatus
from app.models.order import OrderStatus


@pytest.fixture
async def integration_session(integration_db_guard):
    # Additional protection against production database usage.
    assert engine.url.database == "macketi_test"

    try:
        async with engine.connect() as connection:
            transaction = await connection.begin()

            try:
                database = await connection.scalar(
                    text("SELECT current_database()")
                )

                assert database == "macketi_test"

                async with AsyncSession(
                    bind=connection,
                    expire_on_commit=False,
                    join_transaction_mode="create_savepoint",
                ) as session:

                    yield session

            finally:
                if transaction.is_active:
                    await transaction.rollback()

    finally:
        await engine.dispose()


@pytest.fixture
async def client(integration_session):

    async def override_get_db():
        try:
            yield integration_session
            await integration_session.commit()
        except Exception:
            await integration_session.rollback()
            raise

    app.dependency_overrides[get_db] = override_get_db

    try:
        async with AsyncClient(
            transport=ASGITransport(app=app),
            base_url="http://testserver",
        ) as test_client:
            yield test_client
    finally:
        app.dependency_overrides.pop(get_db, None)


PREFIX = settings.API_V1_PREFIX
PASSWORD = "MacketiTest2026!"


def check(response, expected_status):
    assert response.status_code == expected_status, (
        f"Expected {expected_status}, "
        f"received {response.status_code}: "
        f"{response.text}"
    )

    return response.json()


def auth_headers(token):
    return {
        "Authorization": f"Bearer {token}"
    }


async def register_and_login(client, role_name):
    email = f"{role_name}-{uuid4().hex}@example.com"

    response = await client.post(
        f"{PREFIX}/auth/register",
        json={
            "email": email,
            "password": PASSWORD,
            "full_name": f"Integration {role_name}",
        },
    )

    user = check(response, 201)

    response = await client.post(
        f"{PREFIX}/auth/login",
        json={
            "email": email,
            "password": PASSWORD,
        },
    )

    login = check(response, 200)

    return user, login["access_token"]


# ============================================================
# DATABASE CONNECTION
# ============================================================

@pytest.mark.asyncio
async def test_real_database_connection(integration_session):
    result = await integration_session.execute(
        text("SELECT current_database()")
    )

    assert result.scalar_one() == "macketi_test"


# ============================================================
# AUTHENTICATION
# ============================================================

@pytest.mark.asyncio
async def test_real_registration_and_login(
    client,
    integration_session,
):
    user, token = await register_and_login(
        client,
        "buyer",
    )

    response = await client.get(
        f"{PREFIX}/auth/me",
        headers=auth_headers(token),
    )

    current_user = check(response, 200)

    assert current_user["id"] == user["id"]
    assert current_user["email"] == user["email"]
    assert current_user["roles"] == ["buyer"]

    db_user = await integration_session.get(
        User,
        user["id"],
    )

    assert db_user is not None
    assert db_user.password_hash != PASSWORD


# ============================================================
# COMPLETE MARKETPLACE FLOW
# ============================================================

@pytest.mark.asyncio
async def test_complete_marketplace_flow(
    client,
    integration_session,
):
    suffix = uuid4().hex[:12]

    # --------------------------------------------------------
    # 1. CREATE USERS
    # --------------------------------------------------------

    buyer, buyer_token = await register_and_login(
        client,
        "buyer",
    )

    vendor, vendor_token = await register_and_login(
        client,
        "vendor",
    )

    admin, admin_token = await register_and_login(
        client,
        "admin",
    )

    buyer_headers = auth_headers(buyer_token)
    vendor_headers = auth_headers(vendor_token)
    admin_headers = auth_headers(admin_token)

    # Promote only the fictional administrator.
    admin_user = await integration_session.get(
        User,
        admin["id"],
    )

    admin_user.roles = [
        UserRole.BUYER,
        UserRole.ADMIN,
    ]

    await integration_session.commit()

    # --------------------------------------------------------
    # 2. CREATE STORE
    # --------------------------------------------------------

    store_slug = f"integration-store-{suffix}"

    response = await client.post(
        f"{PREFIX}/stores",
        headers=vendor_headers,
        json={
            "name": "Integration Store",
            "slug": store_slug,
            "city": "Malabo",
        },
    )

    store = check(response, 201)

    store_id = store["id"]

    assert store["is_verified"] is False

    # Unverified store must not be public.
    response = await client.get(
        f"{PREFIX}/stores/{store_slug}"
    )

    assert response.status_code == 404

    # Buyer cannot verify a store.
    response = await client.post(
        f"{PREFIX}/stores/{store_id}/verify",
        headers=buyer_headers,
    )

    assert response.status_code == 403

    # Administrator verifies the store.
    response = await client.post(
        f"{PREFIX}/stores/{store_id}/verify",
        headers=admin_headers,
    )

    verified_store = check(response, 200)

    assert verified_store["is_verified"] is True

    response = await client.get(
        f"{PREFIX}/stores/{store_slug}"
    )

    check(response, 200)

    # --------------------------------------------------------
    # 3. CREATE AND APPROVE PRODUCT
    # --------------------------------------------------------

    product_slug = f"integration-product-{suffix}"

    response = await client.post(
        f"{PREFIX}/products",
        headers=vendor_headers,
        json={
            "name": "Integration Product",
            "slug": product_slug,
            "description": "Integration test product",
        },
    )

    product = check(response, 201)

    product_id = product["id"]

    assert product["approval_status"] == "pending"

    response = await client.get(
        f"{PREFIX}/products/{product_slug}"
    )

    assert response.status_code == 404

    response = await client.post(
        f"{PREFIX}/admin/products/{product_id}/approve",
        headers=admin_headers,
    )

    approved = check(response, 200)

    assert approved["approval_status"] == "approved"

    # --------------------------------------------------------
    # 4. CREATE OFFER
    # --------------------------------------------------------

    response = await client.post(
        f"{PREFIX}/products/{product_id}/offers",
        headers=vendor_headers,
        json={
            "store_id": store_id,
            "price": 2500,
            "stock": 10,
        },
    )

    offer = check(response, 201)

    offer_id = offer["id"]

    assert offer["stock"] == 10
    assert offer["store_id"] == store_id

    # Check public product details.
    response = await client.get(
        f"{PREFIX}/products/{product_slug}"
    )

    public_product = check(response, 200)

    assert any(
        item["id"] == offer_id
        for item in public_product["offers"]
    )

    # --------------------------------------------------------
    # 5. CREATE SHIPPING ADDRESS
    # --------------------------------------------------------

    address = Address(
        user_id=buyer["id"],
        label="Test address",
        recipient_name="Integration Buyer",
        recipient_phone="000000000",
        city="Malabo",
        address_line="Integration test address",
        is_shipping=True,
        is_default=True,
    )

    integration_session.add(address)

    await integration_session.flush()

    address_id = address.id

    await integration_session.commit()

    # --------------------------------------------------------
    # 6. CREATE ORDER
    # --------------------------------------------------------

    response = await client.post(
        f"{PREFIX}/orders",
        headers=buyer_headers,
        json={
            "shipping_address_id": address_id,
            "items": [
                {
                    "offer_id": offer_id,
                    "quantity": 3,
                }
            ],
        },
    )

    order = check(response, 201)

    order_number = order["order_number"]

    assert order["status"] == OrderStatus.PENDING.value
    assert order["subtotal"] == 7500
    assert order["total"] == 7500
    assert order["currency"] == "XAF"

    assert len(order["items"]) == 1
    assert order["items"][0]["quantity"] == 3

    # --------------------------------------------------------
    # 7. CHECK REAL STOCK
    # --------------------------------------------------------

    result = await integration_session.execute(
        select(Offer)
        .where(Offer.id == offer_id)
        .execution_options(populate_existing=True)
    )

    db_offer = result.scalar_one()

    assert db_offer.stock == 7

    # --------------------------------------------------------
    # 8. REJECT INSUFFICIENT STOCK
    # --------------------------------------------------------

    response = await client.post(
        f"{PREFIX}/orders",
        headers=buyer_headers,
        json={
            "shipping_address_id": address_id,
            "items": [
                {
                    "offer_id": offer_id,
                    "quantity": 8,
                }
            ],
        },
    )

    assert response.status_code == 400

    await integration_session.refresh(db_offer)

    assert db_offer.stock == 7

    # --------------------------------------------------------
    # 9. PROTECT ORDER PRIVACY
    # --------------------------------------------------------

    response = await client.get(
        f"{PREFIX}/orders/{order_number}",
        headers=vendor_headers,
    )

    assert response.status_code == 403

    # --------------------------------------------------------
    # 10. CANCEL ORDER
    # --------------------------------------------------------

    response = await client.post(
        f"{PREFIX}/orders/{order_number}/cancel",
        headers=buyer_headers,
    )

    cancelled = check(response, 200)

    assert cancelled["status"] == OrderStatus.CANCELLED.value

    await integration_session.refresh(db_offer)

    assert db_offer.stock == 10
    assert db_offer.status == OfferStatus.ACTIVE

    # --------------------------------------------------------
    # 11. PREVENT DOUBLE STOCK RESTORATION
    # --------------------------------------------------------

    response = await client.post(
        f"{PREFIX}/orders/{order_number}/cancel",
        headers=buyer_headers,
    )

    assert response.status_code == 400

    await integration_session.refresh(db_offer)

    assert db_offer.stock == 10

@pytest.mark.asyncio
async def test_catalog_offer_filters(
    client,
    integration_session,
):
    from decimal import Decimal

    from app.models.store import Store
    from app.models.product import (
        Product,
        ProductApprovalStatus,
    )

    suffix = uuid4().hex

    vendor = User(
        email=f"catalog-{suffix}@example.com",
        password_hash="test-only",
        roles=[UserRole.VENDOR],
    )

    integration_session.add(vendor)
    await integration_session.flush()

    store_a = Store(
        owner_id=vendor.id,
        name="Catalog Store A",
        slug=f"catalog-a-{suffix}",
        is_active=True,
        is_verified=True,
    )

    store_b = Store(
        owner_id=vendor.id,
        name="Catalog Store B",
        slug=f"catalog-b-{suffix}",
        is_active=True,
        is_verified=True,
    )

    hidden_store = Store(
        owner_id=vendor.id,
        name="Unverified Store",
        slug=f"catalog-hidden-{suffix}",
        is_active=True,
        is_verified=False,
    )

    product_a = Product(
        name=f"Catalog A {suffix}",
        slug=f"catalog-product-a-{suffix}",
        is_active=True,
        approval_status=ProductApprovalStatus.APPROVED,
    )

    product_b = Product(
        name=f"Catalog B {suffix}",
        slug=f"catalog-product-b-{suffix}",
        is_active=True,
        approval_status=ProductApprovalStatus.APPROVED,
    )

    integration_session.add_all([
        store_a,
        store_b,
        hidden_store,
        product_a,
        product_b,
    ])

    await integration_session.flush()

    integration_session.add_all([
        Offer(
            product_id=product_a.id,
            store_id=store_a.id,
            price=Decimal("5000"),
            stock=0,
            stock_unlimited=False,
            status=OfferStatus.ACTIVE,
        ),
        Offer(
            product_id=product_a.id,
            store_id=store_b.id,
            price=Decimal("8000"),
            stock=10,
            stock_unlimited=False,
            status=OfferStatus.ACTIVE,
        ),
        Offer(
            product_id=product_b.id,
            store_id=store_b.id,
            price=Decimal("6000"),
            stock=10,
            stock_unlimited=False,
            status=OfferStatus.ACTIVE,
        ),
        Offer(
            product_id=product_a.id,
            store_id=hidden_store.id,
            price=Decimal("1000"),
            stock=10,
            stock_unlimited=False,
            status=OfferStatus.ACTIVE,
        ),
    ])

    await integration_session.commit()

    async def search(**filters):
        response = await client.get(
            f"{PREFIX}/products",
            params={
                "q": suffix,
                **filters,
            },
        )

        products = check(response, 200)

        assert int(
            response.headers["X-Total-Count"]
        ) == len(products)

        return [
            product["id"]
            for product in products
        ]

    # Price and availability must match the same offer.
    assert await search(
        max_price=6000,
        in_stock=True,
    ) == [product_b.id]

    # Store and availability must match the same offer.
    assert await search(
        store_id=store_a.id,
        in_stock=True,
    ) == []

    # Both price limits must match the same offer.
    assert await search(
        min_price=5500,
        max_price=7000,
    ) == [product_b.id]

    # Unverified stores must not affect search results.
    assert await search(
        max_price=2000,
    ) == []

    assert await search(
        store_id=hidden_store.id,
    ) == []

    # Sort using the cheapest matching available offer.
    assert await search(
        in_stock=True,
        order_by="price_asc",
    ) == [
        product_b.id,
        product_a.id,
    ]

    assert await search(
        in_stock=True,
        order_by="price_desc",
    ) == [
        product_a.id,
        product_b.id,
    ]

    # Invalid price range.
    response = await client.get(
        f"{PREFIX}/products",
        params={
            "min_price": 9000,
            "max_price": 1000,
        },
    )

    assert response.status_code == 400
@pytest.mark.asyncio
@pytest.mark.parametrize(
    "hash_type",
    ["wordpress_bcrypt", "phpass", "native_bcrypt"],
)
@pytest.mark.parametrize(
    "endpoint",
    ["login", "token"],
)
async def test_legacy_password_upgrade(
    client,
    integration_session,
    hash_type,
    endpoint,
):
    import base64
    import hashlib
    import hmac

    from passlib.hash import bcrypt, phpass

    from app.core.security import (
        verify_password,
        password_needs_upgrade,
    )

    password = "MacketiLegacy2026!"

    if hash_type == "wordpress_bcrypt":
        digest = hmac.new(
            b"wp-sha384",
            password.encode("utf-8"),
            hashlib.sha384,
        ).digest()

        prepared = base64.b64encode(
            digest
        ).decode("ascii")

        old_hash = "$wp" + bcrypt.using(
            ident="2y",
            rounds=4,
        ).hash(prepared)

    elif hash_type == "phpass":
        old_hash = phpass.using(
            rounds=8
        ).hash(password)

    else:
        old_hash = bcrypt.using(
            rounds=4
        ).hash(password)

    email = f"legacy-{uuid4().hex}@example.com"

    user = User(
        email=email,
        password_hash=old_hash,
        roles=[UserRole.BUYER],
        is_active=True,
    )

    integration_session.add(user)
    await integration_session.flush()

    user_id = user.id

    await integration_session.commit()

    async def login(candidate):
        if endpoint == "login":
            return await client.post(
                f"{PREFIX}/auth/login",
                json={
                    "email": email,
                    "password": candidate,
                },
            )

        return await client.post(
            f"{PREFIX}/auth/token",
            data={
                "username": email,
                "password": candidate,
                "grant_type": "password",
            },
        )

    async def stored_hash():
        return await integration_session.scalar(
            select(User.password_hash).where(
                User.id == user_id
            )
        )

    # Incorrect passwords must not modify the hash.
    response = await login("IncorrectPassword")

    assert response.status_code == 401
    assert await stored_hash() == old_hash

    # Successful login must upgrade the hash.
    response = await login(password)

    result = check(response, 200)

    assert result["access_token"]
    assert result["user"]["id"] == user_id

    new_hash = await stored_hash()

    assert new_hash != old_hash
    assert new_hash.startswith("$bcrypt-sha256$")
    assert verify_password(password, new_hash)
    assert not password_needs_upgrade(new_hash)

    # The new token must work.
    response = await client.get(
        f"{PREFIX}/auth/me",
        headers=auth_headers(
            result["access_token"]
        ),
    )

    assert check(response, 200)["id"] == user_id

    # A second login must not regenerate the hash.
    response = await login(password)

    check(response, 200)

    assert await stored_hash() == new_hash


@pytest.mark.asyncio
async def test_inactive_legacy_user_not_upgraded(
    client,
    integration_session,
):
    from passlib.hash import phpass

    password = "MacketiInactive2026!"
    old_hash = phpass.using(
        rounds=8
    ).hash(password)

    email = f"inactive-{uuid4().hex}@example.com"

    user = User(
        email=email,
        password_hash=old_hash,
        roles=[UserRole.BUYER],
        is_active=False,
    )

    integration_session.add(user)
    await integration_session.flush()

    user_id = user.id

    await integration_session.commit()

    response = await client.post(
        f"{PREFIX}/auth/login",
        json={
            "email": email,
            "password": password,
        },
    )

    assert response.status_code == 403

    current_hash = await integration_session.scalar(
        select(User.password_hash).where(
            User.id == user_id
        )
    )

    assert current_hash == old_hash