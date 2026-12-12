import base64
import hashlib
import hmac

import pytest

from passlib.hash import bcrypt, phpass

from app.core.security import (
    hash_password,
    verify_password,
)

from app.core.wordpress_passwords import (
    is_wordpress_hash,
    verify_wordpress_password,
)


PASSWORD = "MacketiTest2026!"


@pytest.fixture
def wp_bcrypt_hash():
    digest = hmac.new(
        b"wp-sha384",
        PASSWORD.encode("utf-8"),
        hashlib.sha384,
    ).digest()

    prepared = base64.b64encode(digest).decode("ascii")

    return "$wp" + bcrypt.using(
        ident="2y",
        rounds=4,
    ).hash(prepared)


@pytest.fixture
def wp_phpass_hash():
    return phpass.using(rounds=8).hash(PASSWORD)


def test_wordpress_bcrypt_valid(wp_bcrypt_hash):
    assert is_wordpress_hash(wp_bcrypt_hash)

    assert verify_password(
        PASSWORD,
        wp_bcrypt_hash,
    )


def test_wordpress_bcrypt_invalid(wp_bcrypt_hash):
    assert not verify_password(
        "WrongPassword",
        wp_bcrypt_hash,
    )


def test_wordpress_phpass_valid(wp_phpass_hash):
    assert is_wordpress_hash(wp_phpass_hash)

    assert verify_password(
        PASSWORD,
        wp_phpass_hash,
    )


def test_wordpress_phpass_invalid(wp_phpass_hash):
    assert not verify_password(
        "WrongPassword",
        wp_phpass_hash,
    )


def test_native_macketi_password():
    password_hash = hash_password(PASSWORD)

    assert not is_wordpress_hash(password_hash)

    assert verify_password(
        PASSWORD,
        password_hash,
    )

    assert not verify_password(
        "WrongPassword",
        password_hash,
    )


@pytest.mark.parametrize(
    "invalid_hash",
    [
        "",
        "invalid",
        "$wp$2y$invalid",
        "$P$invalid",
        "$H$invalid",
    ],
)
def test_invalid_password_hash(invalid_hash):
    assert not verify_password(
        PASSWORD,
        invalid_hash,
    )


def test_wordpress_long_password():
    password = "A" * 100

    digest = hmac.new(
        b"wp-sha384",
        password.encode("utf-8"),
        hashlib.sha384,
    ).digest()

    prepared = base64.b64encode(digest).decode("ascii")

    password_hash = "$wp" + bcrypt.using(
        ident="2y",
        rounds=4,
    ).hash(prepared)

    assert verify_wordpress_password(
        password,
        password_hash,
    )

    assert not verify_wordpress_password(
        password + "B",
        password_hash,
    )
from app.core.security import password_needs_upgrade


def test_native_hash_uses_secure_format():
    password_hash = hash_password(PASSWORD)

    assert password_hash.startswith("$bcrypt-sha256$")
    assert verify_password(PASSWORD, password_hash)
    assert not password_needs_upgrade(password_hash)


def test_wordpress_bcrypt_needs_upgrade(wp_bcrypt_hash):
    assert password_needs_upgrade(wp_bcrypt_hash)


def test_wordpress_phpass_needs_upgrade(wp_phpass_hash):
    assert password_needs_upgrade(wp_phpass_hash)


def test_old_native_bcrypt_needs_upgrade():
    old_hash = bcrypt.using(rounds=4).hash(PASSWORD)

    assert verify_password(PASSWORD, old_hash)
    assert password_needs_upgrade(old_hash)


def test_native_long_password_no_truncation():
    password = "A" * 100

    password_hash = hash_password(password)

    assert verify_password(password, password_hash)

    assert not verify_password(
        password + "B",
        password_hash,
    )

    assert not verify_password(
        "A" * 99 + "B",
        password_hash,
    )


def test_native_unicode_password():
    password = "ContraseñaSeguraÑ" * 10

    password_hash = hash_password(password)

    assert verify_password(password, password_hash)

    assert not verify_password(
        password + "X",
        password_hash,
    )