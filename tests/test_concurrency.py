import asyncio
from decimal import Decimal
from uuid import uuid4

import pytest
from httpx import ASGITransport, AsyncClient
from sqlalchemy import delete, select, text

from app.main import app
from app.core.config import settings
from app.core.security import create_access_token
from app.db.session import engine, async_session_factory

from app.models.user import User, UserRole
from app.models.store import Store
from app.models.product import Product, ProductApprovalStatus
from app.models.offer import Offer, OfferStatus
from app.models.address import Address
from app.models.order import Order
from app.models.order_item import OrderItem


@pytest.mark.asyncio
async def test_concurrent_orders_no_overselling(
    integration_db_guard,
):
    suffix = uuid4().hex

    user_ids = []
    store_id = None
    product_id = None
    offer_id = None

    try:
        # ----------------------------------------------------
        # 1. PREPARE REAL DATABASE RECORDS
        # ----------------------------------------------------

        async with async_session_factory() as db:
            database = await db.scalar(
                text("SELECT current_database()")
            )

            assert database == "macketi_test"

            buyer_a = User(
                email=f"concurrency-a-{suffix}@example.com",
                password_hash="test-only",
                roles=[UserRole.BUYER],
            )

            buyer_b = User(
                email=f"concurrency-b-{suffix}@example.com",
                password_hash="test-only",
                roles=[UserRole.BUYER],
            )

            vendor = User(
                email=f"concurrency-v-{suffix}@example.com",
                password_hash="test-only",
                roles=[UserRole.VENDOR],
            )

            db.add_all([buyer_a, buyer_b, vendor])
            await db.flush()

            user_ids = [
                buyer_a.id,
                buyer_b.id,
                vendor.id,
            ]

            store = Store(
                owner_id=vendor.id,
                name="Concurrency Test Store",
                slug=f"concurrency-store-{suffix}",
                is_active=True,
                is_verified=True,
            )

            product = Product(
                name="Concurrency Test Product",
                slug=f"concurrency-product-{suffix}",
                approval_status=ProductApprovalStatus.APPROVED,
                is_active=True,
            )

            db.add_all([store, product])
            await db.flush()

            store_id = store.id
            product_id = product.id

            offer = Offer(
                store_id=store_id,
                product_id=product_id,
                price=Decimal("2500.00"),
                stock=1,
                stock_unlimited=False,
                status=OfferStatus.ACTIVE,
            )

            address_a = Address(
                user_id=buyer_a.id,
                label="Test",
                recipient_name="Buyer A",
                recipient_phone="000000000",
                city="Malabo",
                address_line="Test address A",
            )

            address_b = Address(
                user_id=buyer_b.id,
                label="Test",
                recipient_name="Buyer B",
                recipient_phone="000000000",
                city="Malabo",
                address_line="Test address B",
            )

            db.add_all([
                offer,
                address_a,
                address_b,
            ])

            await db.flush()

            offer_id = offer.id

            buyers = [
                (buyer_a.id, address_a.id),
                (buyer_b.id, address_b.id),
            ]

            await db.commit()

        # ----------------------------------------------------
        # 2. SEND CONCURRENT HTTP REQUESTS
        # ----------------------------------------------------

        async def purchase(user_id, address_id):
            token = create_access_token(
                subject=user_id
            )

            async with AsyncClient(
                transport=ASGITransport(app=app),
                base_url="http://testserver",
            ) as client:

                return await client.post(
                    f"{settings.API_V1_PREFIX}/orders",
                    headers={
                        "Authorization": f"Bearer {token}"
                    },
                    json={
                        "shipping_address_id": address_id,
                        "items": [
                            {
                                "offer_id": offer_id,
                                "quantity": 1,
                            }
                        ],
                    },
                )

        responses = await asyncio.wait_for(
            asyncio.gather(
                purchase(*buyers[0]),
                purchase(*buyers[1]),
            ),
            timeout=30,
        )

        status_codes = sorted(
            response.status_code
            for response in responses
        )

        assert status_codes == [201, 400], [
            response.text
            for response in responses
        ]

        # ----------------------------------------------------
        # 3. VERIFY PERSISTED DATA
        # ----------------------------------------------------

        async with async_session_factory() as db:

            saved_offer = await db.get(
                Offer,
                offer_id,
            )

            assert saved_offer.stock == 0
            assert (
                saved_offer.status
                == OfferStatus.OUT_OF_STOCK
            )

            result = await db.execute(
                select(Order).where(
                    Order.buyer_id.in_(
                        user_ids[:2]
                    )
                )
            )

            saved_orders = result.scalars().all()

            assert len(saved_orders) == 1
            assert saved_orders[0].total == Decimal(
                "2500.00"
            )

            result = await db.execute(
                select(OrderItem).where(
                    OrderItem.order_id
                    == saved_orders[0].id
                )
            )

            items = result.scalars().all()

            assert len(items) == 1
            assert items[0].quantity == 1
            assert items[0].stock_reserved == 1

    finally:
        # ----------------------------------------------------
        # 4. REMOVE ONLY RECORDS CREATED BY THIS TEST
        # ----------------------------------------------------

        try:
            if user_ids:
                async with async_session_factory() as db:

                    order_ids = select(Order.id).where(
                        Order.buyer_id.in_(user_ids)
                    )

                    await db.execute(
                        delete(OrderItem).where(
                            OrderItem.order_id.in_(
                                order_ids
                            )
                        )
                    )

                    await db.execute(
                        delete(Order).where(
                            Order.buyer_id.in_(user_ids)
                        )
                    )

                    await db.execute(
                        delete(Address).where(
                            Address.user_id.in_(user_ids)
                        )
                    )

                    if offer_id is not None:
                        await db.execute(
                            delete(Offer).where(
                                Offer.id == offer_id
                            )
                        )

                    if product_id is not None:
                        await db.execute(
                            delete(Product).where(
                                Product.id == product_id
                            )
                        )

                    if store_id is not None:
                        await db.execute(
                            delete(Store).where(
                                Store.id == store_id
                            )
                        )

                    await db.execute(
                        delete(User).where(
                            User.id.in_(user_ids)
                        )
                    )

                    await db.commit()

        finally:
            await engine.dispose()
    
@pytest.mark.asyncio
async def test_multi_item_order_rollback(
    integration_db_guard,
):
    suffix = uuid4().hex

    user_ids = []
    product_ids = []
    offer_ids = []
    store_id = None

    try:
        # 1. Prepare database records.

        async with async_session_factory() as db:
            assert await db.scalar(
                text("SELECT current_database()")
            ) == "macketi_test"

            buyer = User(
                email=f"rollback-b-{suffix}@example.com",
                password_hash="test-only",
                roles=[UserRole.BUYER],
            )

            vendor = User(
                email=f"rollback-v-{suffix}@example.com",
                password_hash="test-only",
                roles=[UserRole.VENDOR],
            )

            db.add_all([buyer, vendor])
            await db.flush()

            user_ids = [buyer.id, vendor.id]
            buyer_id = buyer.id

            store = Store(
                owner_id=vendor.id,
                name="Rollback Test Store",
                slug=f"rollback-store-{suffix}",
                is_active=True,
                is_verified=True,
            )

            db.add(store)
            await db.flush()

            store_id = store.id

            address = Address(
                user_id=buyer_id,
                label="Test",
                recipient_name="Test Buyer",
                recipient_phone="000000000",
                city="Malabo",
                address_line="Test address",
            )

            db.add(address)
            await db.flush()

            address_id = address.id

            for index, stock in enumerate([10, 2]):
                product = Product(
                    name=f"Rollback Product {index}",
                    slug=f"rollback-{index}-{suffix}",
                    approval_status=(
                        ProductApprovalStatus.APPROVED
                    ),
                    is_active=True,
                )

                db.add(product)
                await db.flush()

                product_ids.append(product.id)

                offer = Offer(
                    store_id=store_id,
                    product_id=product.id,
                    price=Decimal("2500.00"),
                    stock=stock,
                    stock_unlimited=False,
                    status=OfferStatus.ACTIVE,
                )

                db.add(offer)
                await db.flush()

                offer_ids.append(offer.id)

            await db.commit()

        # Ensure the valid offer is processed first.

        assert offer_ids[0] < offer_ids[1]

        # 2. Submit an invalid multi-item order.

        token = create_access_token(
            subject=buyer_id
        )

        async with AsyncClient(
            transport=ASGITransport(app=app),
            base_url="http://testserver",
        ) as client:

            response = await client.post(
                f"{settings.API_V1_PREFIX}/orders",
                headers={
                    "Authorization": f"Bearer {token}"
                },
                json={
                    "shipping_address_id": address_id,
                    "items": [
                        {
                            "offer_id": offer_ids[0],
                            "quantity": 3,
                        },
                        {
                            "offer_id": offer_ids[1],
                            "quantity": 5,
                        },
                    ],
                },
            )

        assert response.status_code == 400, response.text

        # 3. Verify rollback using a new database session.

        async with async_session_factory() as db:
            first_offer = await db.get(
                Offer, offer_ids[0]
            )

            second_offer = await db.get(
                Offer, offer_ids[1]
            )

            assert first_offer.stock == 10
            assert second_offer.stock == 2

            assert first_offer.status == OfferStatus.ACTIVE
            assert second_offer.status == OfferStatus.ACTIVE

            result = await db.execute(
                select(Order).where(
                    Order.buyer_id == buyer_id
                )
            )

            assert result.scalars().all() == []

            result = await db.execute(
                select(OrderItem).where(
                    OrderItem.offer_id.in_(offer_ids)
                )
            )

            assert result.scalars().all() == []

    finally:
        # 4. Clean up only records created by this test.

        try:
            if user_ids:
                async with async_session_factory() as db:
                    order_ids = select(Order.id).where(
                        Order.buyer_id.in_(user_ids)
                    )

                    await db.execute(
                        delete(OrderItem).where(
                            OrderItem.order_id.in_(order_ids)
                        )
                    )

                    await db.execute(
                        delete(Order).where(
                            Order.buyer_id.in_(user_ids)
                        )
                    )

                    await db.execute(
                        delete(Address).where(
                            Address.user_id.in_(user_ids)
                        )
                    )

                    if offer_ids:
                        await db.execute(
                            delete(Offer).where(
                                Offer.id.in_(offer_ids)
                            )
                        )

                    if product_ids:
                        await db.execute(
                            delete(Product).where(
                                Product.id.in_(product_ids)
                            )
                        )

                    if store_id is not None:
                        await db.execute(
                            delete(Store).where(
                                Store.id == store_id
                            )
                        )

                    await db.execute(
                        delete(User).where(
                            User.id.in_(user_ids)
                        )
                    )

                    await db.commit()

        finally:
            await engine.dispose()