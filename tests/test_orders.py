from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
from fastapi import HTTPException
from pydantic import ValidationError

from app.api.v1.endpoints import orders
from app.models.offer import OfferStatus
from app.models.order import OrderStatus, PaymentMethod
from app.models.user import UserRole
from app.schemas.order import (
    OrderCreate,
    OrderItemCreate,
    OrderStatusUpdate,
)


def make_db(*values):
    db = AsyncMock()
    db.add = Mock()

    results = []

    for value in values:
        result = Mock()
        result.scalar_one_or_none.return_value = value
        result.scalar_one.return_value = value
        results.append(result)

    db.execute.side_effect = results

    return db


def make_user(user_id=1):
    return SimpleNamespace(
        id=user_id,
        roles=[UserRole.BUYER],
    )


def make_order(status=OrderStatus.PENDING):
    return SimpleNamespace(
        id=1,
        buyer_id=1,
        status=status,
        payment_method=PaymentMethod.COD,
        items=[],
        cancelled_at=None,
    )


# ============================================================
# ORDER NUMBER
# ============================================================

@pytest.mark.asyncio
async def test_order_number_format():
    db = make_db(15)

    result = await orders._generate_order_number(db)

    year = datetime.now(timezone.utc).year

    assert result == f"MK-{year}-00015"


# ============================================================
# SCHEMA VALIDATION
# ============================================================

@pytest.mark.parametrize("quantity", [0, -1, 10001])
def test_invalid_quantity(quantity):
    with pytest.raises(ValidationError):
        OrderItemCreate(
            offer_id=1,
            quantity=quantity,
        )


@pytest.mark.parametrize("offer_id", [0, -1])
def test_invalid_offer_id(offer_id):
    with pytest.raises(ValidationError):
        OrderItemCreate(
            offer_id=offer_id,
            quantity=1,
        )


def test_empty_order_rejected():
    with pytest.raises(ValidationError):
        OrderCreate(
            shipping_address_id=1,
            items=[],
        )


def test_invalid_shipping_address():
    with pytest.raises(ValidationError):
        OrderCreate(
            shipping_address_id=0,
            items=[
                OrderItemCreate(
                    offer_id=1,
                    quantity=1,
                )
            ],
        )


def test_order_item_limit():
    with pytest.raises(ValidationError):
        OrderCreate(
            shipping_address_id=1,
            items=[
                OrderItemCreate(
                    offer_id=i,
                    quantity=1,
                )
                for i in range(1, 102)
            ],
        )


# ============================================================
# CREATE ORDER
# ============================================================

@pytest.mark.asyncio
async def test_shipping_address_not_found():
    db = make_db(None)

    data = OrderCreate(
        shipping_address_id=1,
        items=[
            OrderItemCreate(
                offer_id=1,
                quantity=1,
            )
        ],
    )

    with pytest.raises(HTTPException) as exc:
        await orders.create_order(
            data=data,
            current_user=make_user(),
            db=db,
        )

    assert exc.value.status_code == 404
    db.add.assert_not_called()


@pytest.mark.asyncio
async def test_duplicate_offers_rejected():
    db = make_db(SimpleNamespace(id=1))

    data = OrderCreate(
        shipping_address_id=1,
        items=[
            OrderItemCreate(offer_id=1, quantity=1),
            OrderItemCreate(offer_id=1, quantity=2),
        ],
    )

    with pytest.raises(HTTPException) as exc:
        await orders.create_order(
            data=data,
            current_user=make_user(),
            db=db,
        )

    assert exc.value.status_code == 400
    db.add.assert_not_called()


@pytest.mark.asyncio
async def test_insufficient_stock():
    offer = SimpleNamespace(
        id=1,
        status=OfferStatus.ACTIVE,
        requires_prescription=False,
        stock_unlimited=False,
        stock=2,
    )

    db = make_db(
        SimpleNamespace(id=1),
        offer,
    )

    data = OrderCreate(
        shipping_address_id=1,
        items=[
            OrderItemCreate(
                offer_id=1,
                quantity=5,
            )
        ],
    )

    with pytest.raises(HTTPException) as exc:
        await orders.create_order(
            data=data,
            current_user=make_user(),
            db=db,
        )

    assert exc.value.status_code == 400
    assert offer.stock == 2
    db.add.assert_not_called()


@pytest.mark.asyncio
async def test_inactive_offer_rejected():
    offer = SimpleNamespace(
        id=1,
        status=OfferStatus.PAUSED,
    )

    db = make_db(
        SimpleNamespace(id=1),
        offer,
    )

    data = OrderCreate(
        shipping_address_id=1,
        items=[
            OrderItemCreate(
                offer_id=1,
                quantity=1,
            )
        ],
    )

    with pytest.raises(HTTPException) as exc:
        await orders.create_order(
            data=data,
            current_user=make_user(),
            db=db,
        )

    assert exc.value.status_code == 400


# ============================================================
# STOCK RESTORATION
# ============================================================

@pytest.mark.asyncio
async def test_restore_stock():
    offer = SimpleNamespace(
        stock=5,
        stock_unlimited=False,
        status=OfferStatus.ACTIVE,
        deleted_at=None,
    )

    order = make_order()
    order.items = [
        SimpleNamespace(
            offer_id=1,
            quantity=3,
            stock_reserved=3,
        )
    ]

    db = make_db(offer)

    await orders._restore_order_stock(db, order)

    assert offer.stock == 8


@pytest.mark.asyncio
async def test_restore_out_of_stock_offer():
    offer = SimpleNamespace(
        stock=0,
        stock_unlimited=False,
        status=OfferStatus.OUT_OF_STOCK,
        deleted_at=None,
    )

    order = make_order()
    order.items = [
        SimpleNamespace(
            offer_id=1,
            quantity=4,
            stock_reserved=4,
        )
    ]

    db = make_db(offer)

    await orders._restore_order_stock(db, order)

    assert offer.stock == 4
    assert offer.status == OfferStatus.ACTIVE


@pytest.mark.asyncio
async def test_unlimited_stock_unchanged():
    offer = SimpleNamespace(
        stock=0,
        stock_unlimited=True,
    )

    order = make_order()
    order.items = [
        SimpleNamespace(
            offer_id=1,
            quantity=10,
            stock_reserved=0,
        )
    ]

    db = make_db(offer)

    await orders._restore_order_stock(db, order)

    assert offer.stock == 0


# ============================================================
# ORDER PERMISSIONS
# ============================================================

@pytest.mark.asyncio
async def test_other_buyer_cannot_view_order():
    db = make_db(make_order())

    with pytest.raises(HTTPException) as exc:
        await orders.get_order(
            order_number="MK-TEST",
            current_user=make_user(2),
            db=db,
        )

    assert exc.value.status_code == 403


@pytest.mark.asyncio
async def test_other_buyer_cannot_cancel_order():
    db = make_db(make_order())

    with pytest.raises(HTTPException) as exc:
        await orders.cancel_order(
            order_number="MK-TEST",
            current_user=make_user(2),
            db=db,
        )

    assert exc.value.status_code == 403


@pytest.mark.asyncio
async def test_cancel_pending_order():
    order = make_order()
    db = make_db(order)

    result = await orders.cancel_order(
        order_number="MK-TEST",
        current_user=make_user(),
        db=db,
    )

    assert result.status == OrderStatus.CANCELLED
    assert result.cancelled_at is not None


@pytest.mark.asyncio
async def test_cannot_cancel_twice():
    order = make_order(OrderStatus.CANCELLED)
    db = make_db(order)

    with pytest.raises(HTTPException) as exc:
        await orders.cancel_order(
            order_number="MK-TEST",
            current_user=make_user(),
            db=db,
        )

    assert exc.value.status_code == 400
    db.flush.assert_not_awaited()


# ============================================================
# STATUS TRANSITIONS
# ============================================================

@pytest.mark.asyncio
async def test_invalid_status_transition():
    order = make_order(OrderStatus.PENDING)
    db = make_db(order)

    admin = SimpleNamespace(
        id=2,
        roles=[UserRole.ADMIN],
    )

    with pytest.raises(HTTPException) as exc:
        await orders.update_order_status(
            order_number="MK-TEST",
            data=OrderStatusUpdate(
                status=OrderStatus.DELIVERED,
            ),
            current_admin=admin,
            db=db,
        )

    assert exc.value.status_code == 400


@pytest.mark.asyncio
async def test_confirm_order():
    order = make_order()
    db = make_db(order)

    admin = SimpleNamespace(
        id=2,
        roles=[UserRole.ADMIN],
    )

    result = await orders.update_order_status(
        order_number="MK-TEST",
        data=OrderStatusUpdate(
            status=OrderStatus.CONFIRMED,
        ),
        current_admin=admin,
        db=db,
    )

    assert result.status == OrderStatus.CONFIRMED
    assert result.confirmed_at is not None


@pytest.mark.asyncio
async def test_repeated_status_update_is_safe():
    order = make_order(OrderStatus.CANCELLED)
    db = make_db(order)

    admin = SimpleNamespace(
        id=2,
        roles=[UserRole.ADMIN],
    )

    result = await orders.update_order_status(
        order_number="MK-TEST",
        data=OrderStatusUpdate(
            status=OrderStatus.CANCELLED,
        ),
        current_admin=admin,
        db=db,
    )

    assert result.status == OrderStatus.CANCELLED
    db.flush.assert_not_awaited()
    assert db.execute.await_count == 1

@pytest.mark.asyncio
async def test_restore_stock_after_switch_to_unlimited():
    offer = SimpleNamespace(
        stock=7,
        stock_unlimited=True,
        status=OfferStatus.ACTIVE,
        deleted_at=None,
    )

    order = make_order()

    order.items = [
        SimpleNamespace(
            offer_id=1,
            quantity=3,
            stock_reserved=3,
        )
    ]

    db = make_db(offer)

    await orders._restore_order_stock(db, order)

    assert offer.stock == 10


@pytest.mark.asyncio
async def test_no_stock_restore_after_switch_to_limited():
    offer = SimpleNamespace(
        stock=5,
        stock_unlimited=False,
        status=OfferStatus.ACTIVE,
        deleted_at=None,
    )

    order = make_order()

    order.items = [
        SimpleNamespace(
            offer_id=1,
            quantity=3,
            stock_reserved=0,
        )
    ]

    db = make_db(offer)

    await orders._restore_order_stock(db, order)

    assert offer.stock == 5