from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
from fastapi import HTTPException
from pydantic import ValidationError

from app.api.v1.endpoints import products, stores, offers
from app.models.user import UserRole
from app.schemas.offer import OfferCreate, OfferUpdate
from app.schemas.product import ProductCreate
from app.schemas.attribute import ProductAttributesUpdate


def make_db(*values):
    db = AsyncMock()
    db.add = Mock()

    results = []

    for value in values:
        result = Mock()
        result.scalar_one_or_none.return_value = value
        results.append(result)

    db.execute.side_effect = results

    return db


# ============================================================
# STORES
# ============================================================

def test_store_owner_allowed():
    store = SimpleNamespace(owner_id=1)

    stores._ensure_owner(store, user_id=1)


def test_store_non_owner_denied():
    store = SimpleNamespace(owner_id=1)

    with pytest.raises(HTTPException) as exc:
        stores._ensure_owner(store, user_id=2)

    assert exc.value.status_code == 403


def test_admin_can_manage_store():
    store = SimpleNamespace(owner_id=1)

    stores._ensure_owner(
        store,
        user_id=2,
        is_admin=True,
    )


@pytest.mark.asyncio
async def test_missing_public_store():
    db = make_db(None)

    with pytest.raises(HTTPException) as exc:
        await stores.get_store(
            slug="missing-store",
            db=db,
        )

    assert exc.value.status_code == 404


# ============================================================
# PRODUCTS
# ============================================================

@pytest.mark.asyncio
async def test_product_detail_returns_product():
    product = SimpleNamespace(id=1)
    db = make_db(product)

    result = await products.get_product(
        slug="test-product",
        db=db,
    )

    assert result is product


@pytest.mark.asyncio
async def test_missing_product():
    db = make_db(None)

    with pytest.raises(HTTPException) as exc:
        await products.get_product(
            slug="missing-product",
            db=db,
        )

    assert exc.value.status_code == 404


@pytest.mark.asyncio
async def test_buyer_cannot_propose_product():
    user = SimpleNamespace(
        id=1,
        roles=[UserRole.BUYER],
    )

    data = ProductCreate(
        name="Test product",
        slug="test-product",
    )

    db = AsyncMock()

    with pytest.raises(HTTPException) as exc:
        await products.create_product(
            data=data,
            current_user=user,
            db=db,
        )

    assert exc.value.status_code == 403
    db.execute.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "role",
    [UserRole.BUYER, UserRole.VENDOR],
)
async def test_shared_attributes_protected(role):
    user = SimpleNamespace(
        id=1,
        roles=[role],
    )

    product = SimpleNamespace(
        id=1,
        attribute_values=[],
    )

    db = make_db(product)

    data = ProductAttributesUpdate(
        value_ids=[],
    )

    with pytest.raises(HTTPException) as exc:
        await products.set_product_attributes(
            product_id=1,
            data=data,
            current_user=user,
            db=db,
        )

    assert exc.value.status_code == 403
    db.flush.assert_not_awaited()


# ============================================================
# OFFERS
# ============================================================

def test_offer_requires_store():
    with pytest.raises(ValidationError):
        OfferCreate(price=1000)


def test_offer_accepts_valid_store():
    data = OfferCreate(
        store_id=1,
        price=1000,
        stock=10,
    )

    assert data.store_id == 1
    assert data.stock == 10


@pytest.mark.parametrize("price", [0, -100])
def test_invalid_offer_price(price):
    with pytest.raises(ValidationError):
        OfferCreate(
            store_id=1,
            price=price,
        )


def test_negative_stock_rejected():
    with pytest.raises(ValidationError):
        OfferCreate(
            store_id=1,
            price=1000,
            stock=-1,
        )


@pytest.mark.asyncio
async def test_offer_without_eligible_store():
    user = SimpleNamespace(
        id=1,
        roles=[UserRole.VENDOR],
    )

    data = OfferCreate(
        store_id=2,
        price=1000,
        stock=10,
    )

    db = make_db(
        SimpleNamespace(id=1),
        None,
    )

    with pytest.raises(HTTPException) as exc:
        await products.create_offer(
            product_id=1,
            data=data,
            current_user=user,
            db=db,
        )

    assert exc.value.status_code == 400
    db.add.assert_not_called()


@pytest.mark.asyncio
async def test_non_owner_cannot_update_offer():
    user = SimpleNamespace(
        id=2,
        roles=[UserRole.VENDOR],
    )

    offer = SimpleNamespace(
        id=1,
        store=SimpleNamespace(owner_id=1),
    )

    db = make_db(offer)

    with pytest.raises(HTTPException) as exc:
        await offers.update_offer(
            offer_id=1,
            data=OfferUpdate(price=2000),
            current_user=user,
            db=db,
        )

    assert exc.value.status_code == 403
    db.flush.assert_not_awaited()


@pytest.mark.asyncio
async def test_non_owner_cannot_delete_offer():
    user = SimpleNamespace(
        id=2,
        roles=[UserRole.VENDOR],
    )

    offer = SimpleNamespace(
        id=1,
        store=SimpleNamespace(owner_id=1),
    )

    db = make_db(offer)

    with pytest.raises(HTTPException) as exc:
        await offers.delete_offer(
            offer_id=1,
            current_user=user,
            db=db,
        )

    assert exc.value.status_code == 403
    db.flush.assert_not_awaited()