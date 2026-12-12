import asyncio
from collections import Counter
from getpass import getpass

import pymysql
from sqlalchemy import text
from sqlalchemy.ext.asyncio import create_async_engine

from app.db.session import engine


def load_wordpress_stores():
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
                SELECT
                    u.ID AS wordpress_id,
                    MAX(
                        CASE
                            WHEN m.meta_key = 'dokan_store_name'
                            THEN m.meta_value
                        END
                    ) AS store_name,
                    MAX(
                        CASE
                            WHEN m.meta_key = 'dokan_enable_selling'
                            THEN m.meta_value
                        END
                    ) AS selling_enabled,
                    MAX(
                        CASE
                            WHEN m.meta_key = 'dokan_profile_settings'
                            THEN m.meta_value
                        END
                    ) AS profile_settings
                FROM wp_users u
                JOIN wp_usermeta m
                    ON m.user_id = u.ID
                WHERE m.meta_key IN (
                    'dokan_store_name',
                    'dokan_enable_selling',
                    'dokan_profile_settings'
                )
                GROUP BY u.ID
            """)

            stores = cursor.fetchall()

            cursor.execute("""
                SELECT
                    post_author,
                    COUNT(*) AS total
                FROM wp_posts
                WHERE post_type = 'product'
                GROUP BY post_author
            """)

            product_counts = {
                row["post_author"]: row["total"]
                for row in cursor.fetchall()
            }

            return stores, product_counts

    finally:
        connection.close()


async def main():
    source, product_counts = load_wordpress_stores()

    target = create_async_engine(
        engine.url.set(
            database="macketi_migration_test"
        ),
        echo=False,
    )

    try:
        async with target.connect() as conn:
            database = await conn.scalar(
                text("SELECT current_database()")
            )

            assert database == "macketi_migration_test"

            result = await conn.execute(text("""
                SELECT
                    m.wordpress_id,
                    u.id AS user_id,
                    u.roles,
                    s.id AS store_id,
                    s.name AS store_name,
                    s.is_active,
                    s.is_verified
                FROM wordpress_user_map m
                JOIN users u
                    ON u.id = m.user_id
                LEFT JOIN stores s
                    ON s.owner_id = u.id
            """))

            mapped = {}

            for row in result.mappings():
                mapped.setdefault(
                    row["wordpress_id"], []
                ).append(row)

            stats = Counter()

            print("\n=== STORE RECONCILIATION ===")

            for store in source:
                wp_id = store["wordpress_id"]
                selling = store["selling_enabled"]
                name = store["store_name"]
                profile = store["profile_settings"]

                stats["Source store candidates"] += 1

                if name:
                    stats["With store name"] += 1

                if profile:
                    stats["With profile settings"] += 1

                if selling == "yes":
                    stats["Selling enabled"] += 1
                elif selling == "no":
                    stats["Selling disabled"] += 1
                else:
                    stats["Selling status unknown"] += 1

                matches = mapped.get(wp_id, [])

                if not matches:
                    stats["Owner not mapped"] += 1
                    print(f"WP ID {wp_id}: Owner not mapped")
                    continue

                existing = [
                    row for row in matches
                    if row["store_id"] is not None
                ]

                if len(existing) == 1:
                    stats["Existing stores matched"] += 1

                elif len(existing) > 1:
                    stats["Multiple stores for owner"] += 1

                    print(
                        f"WP ID {wp_id}: "
                        f"{len(existing)} existing stores"
                    )

                else:
                    stats["Missing local stores"] += 1

                    print(
                        f"WP ID {wp_id}: "
                        f"Missing store | "
                        f"Selling: {selling} | "
                        f"Has name: {bool(name)} | "
                        f"Products: "
                        f"{product_counts.get(wp_id, 0)}"
                    )

            print("\n=== SUMMARY ===")

            for key, value in sorted(stats.items()):
                print(f"{key}: {value}")

            print("\n=== LOCAL STORE STATUS ===")

            result = await conn.execute(text("""
                SELECT
                    is_active,
                    is_verified,
                    COUNT(*)
                FROM stores
                GROUP BY is_active, is_verified
            """))

            for row in result:
                print(row)

    finally:
        await target.dispose()
        await engine.dispose()


if __name__ == "__main__":
    asyncio.run(main())