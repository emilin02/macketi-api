import argparse
import asyncio
import re
import unicodedata

from collections import Counter
from getpass import getpass

import phpserialize
import pymysql

from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import (
    AsyncSession,
    create_async_engine,
)

from app.db.session import engine
from app.models.store import Store
from app.models.user import User, UserRole


TARGET_DATABASE = "macketi_migration_test"

DEFERRED_STORES = {1, 433, 544}


def clean(value, max_length=None):
    if not isinstance(value, str):
        return None

    value = value.strip()

    if not value:
        return None

    if max_length and len(value) > max_length:
        return None

    return value


def slugify(value):
    value = unicodedata.normalize("NFKD", value)
    value = value.encode("ascii", "ignore").decode()
    value = value.lower()
    value = re.sub(r"[^a-z0-9]+", "-", value)
    return value.strip("-")


def parse_profile(raw):
    if not raw:
        return {}

    if isinstance(raw, str):
        raw = raw.encode("utf-8")

    def php_object_hook(class_name, properties):
        return dict(properties)

    result = phpserialize.loads(
        raw,
        decode_strings=True,
        charset="utf-8",
        object_hook=php_object_hook,
    )

    if not isinstance(result, dict):
        raise ValueError("Invalid Dokan profile")

    return result


def load_source():
    connection = pymysql.connect(
        host="127.0.0.1",
        port=3306,
        user="root",
        password=getpass("MySQL password: "),
        database="macketi_wordpress",
        charset="utf8mb4",
        cursorclass=pymysql.cursors.DictCursor,
    )

    try:
        with connection.cursor() as cursor:
            cursor.execute("""
                SELECT user_id, meta_key, meta_value
                FROM wp_usermeta
                WHERE meta_key IN (
                    'dokan_store_name',
                    'dokan_enable_selling',
                    'dokan_profile_settings'
                )
                ORDER BY user_id, umeta_id
            """)

            source = {}

            for row in cursor.fetchall():
                wp_id = row["user_id"]
                key = row["meta_key"]
                value = row["meta_value"]

                metadata = source.setdefault(wp_id, {})

                if key in metadata:
                    if metadata[key] != value:
                        raise ValueError(
                            f"Conflicting metadata: "
                            f"WP ID {wp_id}, {key}"
                        )

                metadata[key] = value

            return source

    finally:
        connection.close()


async def migrate(apply):
    source = load_source()

    target = create_async_engine(
        engine.url.set(database=TARGET_DATABASE),
        echo=False,
        hide_parameters=True,
    )

    stats = Counter()
    conflicts = []

    try:
        async with AsyncSession(
            target,
            expire_on_commit=False,
        ) as db:

            database = await db.scalar(
                text("SELECT current_database()")
            )

            if database != TARGET_DATABASE:
                raise RuntimeError(
                    "Unsafe migration database"
                )

            print("Database:", database)

            mappings = await db.execute(text("""
                SELECT wordpress_id, user_id
                FROM wordpress_user_map
            """))

            user_map = dict(mappings.all())

            await db.execute(text("""
                LOCK TABLE stores
                IN SHARE ROW EXCLUSIVE MODE
            """))

            result = await db.execute(select(Store))
            stores = result.scalars().all()

            by_owner = {}
            used_slugs = set()

            for store in stores:
                by_owner.setdefault(
                    store.owner_id, []
                ).append(store)

                used_slugs.add(store.slug)

            for wp_id, metadata in sorted(source.items()):

                if wp_id in DEFERRED_STORES:
                    stats["Deferred store candidates"] += 1
                    continue

                user_id = user_map.get(wp_id)

                if user_id is None:
                    conflicts.append(
                        (wp_id, "Owner not mapped")
                    )
                    continue

                user = await db.get(User, user_id)

                if (
                    user is None
                    or user.deleted_at is not None
                    or UserRole.VENDOR not in user.roles
                ):
                    conflicts.append(
                        (wp_id, "Invalid vendor account")
                    )
                    continue

                try:
                    profile = parse_profile(
                        metadata.get(
                            "dokan_profile_settings"
                        )
                    )
                except (ValueError, TypeError) as exc:
                    message = str(exc)

                    if "object_hook" in message:
                        reason = "PHP object requires object_hook"

                    elif isinstance(exc, UnicodeError):
                        reason = "Unicode encoding error"

                    elif "expected" in message.lower():
                        reason = "Unexpected PHP serialization structure"

                    else:
                        reason = "Other PHP serialization error"

                    conflicts.append(
                        (wp_id, f"{reason} [{type(exc).__name__}]")
                    )
                    continue

                selling = metadata.get(
                    "dokan_enable_selling"
                )

                if selling not in {"yes", "no"}:
                    conflicts.append(
                        (wp_id, "Unknown selling status")
                    )
                    continue

                name = (
                    clean(
                        metadata.get("dokan_store_name"),
                        150,
                    )
                    or clean(
                        profile.get("store_name"),
                        150,
                    )
                )

                existing = by_owner.get(user_id, [])

                if len(existing) > 1:
                    conflicts.append(
                        (wp_id, "Multiple local stores")
                    )
                    continue

                if existing:
                    store = existing[0]

                    if store.deleted_at is not None:
                        conflicts.append(
                            (wp_id, "Deleted local store")
                        )
                        continue

                    stats["Existing stores updated"] += 1

                else:
                    if selling != "yes" or not name:
                        conflicts.append(
                            (wp_id, "Incomplete new store")
                        )
                        continue

                    slug = slugify(name)[:100]

                    if not slug:
                        slug = f"store-{wp_id}"

                    if slug in used_slugs:
                        slug = f"{slug}-{wp_id}"

                    if slug in used_slugs:
                        conflicts.append(
                            (wp_id, "Store slug conflict")
                        )
                        continue

                    store = Store(
                        owner_id=user_id,
                        name=name,
                        slug=slug,
                        is_active=False,
                        is_verified=False,
                    )

                    db.add(store)

                    used_slugs.add(slug)

                    by_owner[user_id] = [store]

                    stats["New stores created"] += 1

                if name:
                    store.name = name

                phone = clean(profile.get("phone"), 30)

                if phone:
                    store.phone = phone
                    stats["Phone numbers recovered"] += 1

                description = clean(
                    profile.get("store_description")
                ) or clean(profile.get("biography"))

                if description:
                    store.description = description
                    stats["Descriptions recovered"] += 1

                address = profile.get("address")

                if isinstance(address, dict):

                    city = clean(
                        address.get("city"), 100
                    )

                    if city:
                        store.city = city
                        stats["Cities recovered"] += 1

                    parts = []

                    for key in [
                        "street_1",
                        "street_2",
                        "city",
                        "state",
                        "zip",
                        "country",
                    ]:
                        value = clean(address.get(key))

                        if value:
                            parts.append(value)

                    if parts:
                        store.address = ", ".join(parts)

                        stats["Addresses recovered"] += 1

                store.is_active = (
                    selling == "yes"
                    and user.is_active
                )

                if store.is_active:
                    stats["Active stores"] += 1
                else:
                    stats["Inactive stores"] += 1

                # Preserve existing verification.
                # New stores remain unverified.

                if profile.get("gravatar"):
                    stats["Logo references found"] += 1

                if profile.get("banner"):
                    stats["Banner references found"] += 1

            await db.flush()

            print("\n=== STORE MIGRATION SUMMARY ===")
            print("Source candidates:", len(source))

            for key, value in sorted(stats.items()):
                print(f"{key}: {value}")

            print("Conflicts:", len(conflicts))

            for wp_id, reason in conflicts:
                print(f"WP ID {wp_id}: {reason}")

            if conflicts:
                await db.rollback()

                print(
                    "[BLOCKED] Conflicts detected. "
                    "No changes saved."
                )

            elif apply:
                await db.commit()

                print(
                    "[OK] Store migration committed."
                )

            else:
                await db.rollback()

                print(
                    "[OK] Dry run completed. "
                    "No changes saved."
                )

    finally:
        await target.dispose()
        await engine.dispose()


if __name__ == "__main__":
    parser = argparse.ArgumentParser()

    mode = parser.add_mutually_exclusive_group()

    mode.add_argument(
        "--dry-run",
        action="store_true",
    )

    mode.add_argument(
        "--apply",
        action="store_true",
    )

    args = parser.parse_args()

    asyncio.run(migrate(args.apply))