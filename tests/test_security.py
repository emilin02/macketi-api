from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
from fastapi import HTTPException

from app.api import deps
from app.api.v1.endpoints import auth
from app.models.user import UserRole
from app.schemas.user import UserCreate


def test_public_registration_has_no_roles():
    assert "roles" not in UserCreate.model_fields


@pytest.mark.asyncio
async def test_registration_cannot_create_admin(monkeypatch):
    data = UserCreate(
        email="security@example.com",
        password="TestPassword123",
        roles=["admin"],
    )

    db = AsyncMock()
    db.add = Mock()

    result = Mock()
    result.scalar_one_or_none.return_value = None
    db.execute.return_value = result

    monkeypatch.setattr(
        auth,
        "hash_password",
        lambda password: "test-hash",
    )

    user = await auth.register(data=data, db=db)

    assert user.roles == [UserRole.BUYER]
    assert UserRole.ADMIN not in user.roles
    db.add.assert_called_once_with(user)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "payload",
    [
        None,
        {},
        {"sub": None},
        {"sub": "invalid"},
        {"sub": "0"},
        {"sub": "-1"},
        {"sub": "2147483648"},
        {"sub": 123},
    ],
)
async def test_invalid_token_subject(monkeypatch, payload):
    monkeypatch.setattr(
        deps,
        "decode_access_token",
        lambda token: payload,
    )

    db = AsyncMock()

    with pytest.raises(HTTPException) as exc:
        await deps.get_current_user(
            token="test-token",
            db=db,
        )

    assert exc.value.status_code == 401
    db.execute.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "is_active, deleted_at",
    [
        (False, None),
        (True, "deleted"),
    ],
)
async def test_disabled_user(
    monkeypatch,
    is_active,
    deleted_at,
):
    monkeypatch.setattr(
        deps,
        "decode_access_token",
        lambda token: {"sub": "1"},
    )

    user = SimpleNamespace(
        id=1,
        is_active=is_active,
        deleted_at=deleted_at,
    )

    db = AsyncMock()
    result = Mock()
    result.scalar_one_or_none.return_value = user
    db.execute.return_value = result

    with pytest.raises(HTTPException) as exc:
        await deps.get_current_user(
            token="test-token",
            db=db,
        )

    assert exc.value.status_code == 403


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "role",
    [UserRole.BUYER, UserRole.VENDOR],
)
async def test_non_admin_access_denied(role):
    user = SimpleNamespace(roles=[role])

    with pytest.raises(HTTPException) as exc:
        await deps.get_current_admin(
            current_user=user,
        )

    assert exc.value.status_code == 403


@pytest.mark.asyncio
async def test_admin_access_allowed():
    user = SimpleNamespace(
        roles=[UserRole.ADMIN],
    )

    result = await deps.get_current_admin(
        current_user=user,
    )

    assert result is user