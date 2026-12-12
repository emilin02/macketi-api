import base64
import hashlib
import hmac
import re

from passlib.hash import bcrypt, phpass


WP_BCRYPT_PATTERN = re.compile(
    r"\$wp\$2y\$\d{2}\$[./A-Za-z0-9]{53}"
)

PHPASS_PATTERN = re.compile(
    r"\$[PH]\$[./A-Za-z0-9]{31}"
)


def is_wordpress_hash(password_hash: str) -> bool:
    return bool(
        WP_BCRYPT_PATTERN.fullmatch(password_hash)
        or PHPASS_PATTERN.fullmatch(password_hash)
    )


def verify_wordpress_password(
    password: str,
    password_hash: str,
) -> bool:
    """Verify WordPress bcrypt and legacy PHPass hashes."""

    try:
        if WP_BCRYPT_PATTERN.fullmatch(password_hash):
            cost = int(password_hash[7:9])

            if not 4 <= cost <= 14:
                return False

            digest = hmac.new(
                b"wp-sha384",
                password.encode("utf-8"),
                hashlib.sha384,
            ).digest()

            prepared = base64.b64encode(digest).decode(
                "ascii"
            )

            return bcrypt.verify(
                prepared,
                password_hash[3:],
            )

        if PHPASS_PATTERN.fullmatch(password_hash):
            alphabet = (
                "./0123456789"
                "ABCDEFGHIJKLMNOPQRSTUVWXYZ"
                "abcdefghijklmnopqrstuvwxyz"
            )

            rounds = alphabet.index(password_hash[3])

            if not 7 <= rounds <= 20:
                return False

            return phpass.verify(
                password,
                password_hash,
            )

        return False

    except (ValueError, TypeError):
        return False