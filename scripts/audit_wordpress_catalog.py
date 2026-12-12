import asyncio

from collections import Counter, defaultdict
from getpass import getpass

import pymysql

from sqlalchemy import text
from sqlalchemy.ext.asyncio import create_async_engine

from app.db.session import engine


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
                SELECT
                    ID AS wordpress_id,
                    post_author AS vendor_id,
                    post_name AS slug,
                    post_status AS status,
                    post_type AS type,
                    post_parent AS parent_id
                FROM wp_posts
                WHERE post_type IN (
                    'product',
                    'product_variation'
                )
            """)

            products = cursor.fetchall()

            cursor.execute("""
                SELECT
                    t.term_id,
                    t.slug,
                    tt.taxonomy,
                    tt.parent
                FROM wp_terms t
                JOIN wp_term_taxonomy tt
                    ON tt.term_id = t.term_id
                WHERE tt.taxonomy IN (
                    'product_cat',
                    'product_brand',
                    'product_type'
                )
            """)

            terms = cursor.fetchall()

            cursor.execute("""
                SELECT
                    pm.post_id,
                    pm.meta_key,
                    pm.meta_value
                FROM wp_postmeta pm
                JOIN wp_posts p
                    ON p.ID = pm.post_id
                WHERE p.post_type IN (
                    'product',
                    'product_variation'
                )
                AND pm.meta_key IN (
                    '_price',
                    '_regular_price',
                    '_sale_price',
                    '_sku',
                    '_stock',
                    '_stock_status',
                    '_manage_stock',
                    '_backorders',
                    '_thumbnail_id',
                    '_product_image_gallery'
                )
            """)

            metadata = defaultdict(dict)
            duplicates = Counter()

            for row in cursor.fetchall():
                pid = row["post_id"]
                key = row["meta_key"]
                value = row["meta_value"]

                if (
                    key in metadata[pid]
                    and metadata[pid][key] != value
                ):
                    duplicates[key] += 1

                metadata[pid][key] = value

            cursor.execute("""
                SELECT
                    tr.object_id,
                    t.slug AS product_type
                FROM wp_term_relationships tr
                JOIN wp_term_taxonomy tt
                    ON tt.term_taxonomy_id =
                       tr.term_taxonomy_id
                JOIN wp_terms t
                    ON t.term_id = tt.term_id
                WHERE tt.taxonomy = 'product_type'
            """)

            product_types = Counter(
                row["product_type"]
                for row in cursor.fetchall()
            )

            return (
                products,
                terms,
                metadata,
                duplicates,
                product_types,
            )

    finally:
        connection.close()


async def main():

    (
        source,
        terms,
        metadata,
        duplicates,
        product_types,
    ) = load_source()

    target = create_async_engine(
        engine.url.set(
            database="macketi_migration_test"
        ),
        echo=False,
        hide_parameters=True,
    )

    try:
        async with target.connect() as conn:

            database = await conn.scalar(
                text("SELECT current_database()")
            )

            assert database == "macketi_migration_test"

            print("Database:", database)

            result = await conn.execute(text("""
                SELECT id, slug
                FROM products
            """))

            local_products = dict(
                (row.slug, row.id)
                for row in result
            )

            result = await conn.execute(text("""
                SELECT
                    m.wordpress_id,
                    s.id
                FROM wordpress_user_map m
                JOIN stores s
                    ON s.owner_id = m.user_id
                WHERE s.deleted_at IS NULL
            """))

            store_map = defaultdict(list)

            for row in result:
                store_map[row.wordpress_id].append(
                    row.id
                )

            result = await conn.execute(text("""
                SELECT product_id, store_id
                FROM offers
                WHERE deleted_at IS NULL
            """))

            local_offers = Counter(
                (row.product_id, row.store_id)
                for row in result
            )

            result = await conn.execute(text("""
                SELECT slug FROM categories
            """))

            local_categories = {
                row.slug for row in result
            }

            result = await conn.execute(text("""
                SELECT slug FROM brands
            """))

            local_brands = {
                row.slug for row in result
            }

            stats = Counter()
            statuses = Counter()
            stock_statuses = Counter()
            matched_products = set()

            slug_counts = Counter(
                p["slug"]
                for p in source
                if p["type"] == "product"
                and p["slug"]
            )

            for product in source:

                wp_id = product["wordpress_id"]
                slug = product["slug"]
                meta = metadata.get(wp_id, {})

                if product["type"] == "product_variation":
                    stats["Source variations"] += 1

                    if meta.get("_price"):
                        stats["Variations with price"] += 1

                    continue

                stats["Source products"] += 1
                statuses[product["status"]] += 1

                if meta.get("_price"):
                    stats["Products with price"] += 1
                else:
                    stats["Products without price"] += 1

                if meta.get("_sku"):
                    stats["Products with SKU"] += 1

                if meta.get("_manage_stock") == "yes":
                    stats["Products managing stock"] += 1

                if meta.get("_thumbnail_id") not in (
                    None, "", "0"
                ):
                    stats["Products with thumbnail"] += 1

                if meta.get("_product_image_gallery"):
                    stats["Products with gallery"] += 1

                stock_statuses[
                    meta.get("_stock_status", "missing")
                ] += 1

                owners = store_map.get(
                    product["vendor_id"], []
                )

                if len(owners) != 1:
                    stats["Products without unique store"] += 1

                if not slug:
                    stats["Products without slug"] += 1
                    continue

                if slug_counts[slug] > 1:
                    stats["Products with ambiguous slug"] += 1
                    continue

                product_id = local_products.get(slug)

                if product_id is None:
                    stats["Products without slug match"] += 1
                    continue

                stats["Products matched by slug"] += 1
                matched_products.add(product_id)

                if len(owners) != 1:
                    continue

                offer_count = local_offers.get(
                    (product_id, owners[0]), 0
                )

                if offer_count == 1:
                    stats["Existing offers matched"] += 1

                elif offer_count == 0:
                    stats["Matched products missing offer"] += 1

                else:
                    stats["Ambiguous existing offers"] += 1

            print("\n=== CATALOG RECONCILIATION ===")

            for key, value in sorted(stats.items()):
                print(f"{key}: {value}")

            print(
                "Local products without source match:",
                len(local_products) - len(matched_products),
            )

            print("\n=== PRODUCT STATUSES ===")

            for key, value in sorted(statuses.items()):
                print(f"{key}: {value}")

            print("\n=== PRODUCT TYPES ===")

            for key, value in sorted(product_types.items()):
                print(f"{key}: {value}")

            print("\n=== STOCK STATUSES ===")

            for key, value in sorted(stock_statuses.items()):
                print(f"{key}: {value}")

            print("\n=== CATEGORIES AND BRANDS ===")

            categories = [
                t for t in terms
                if t["taxonomy"] == "product_cat"
            ]

            brands = [
                t for t in terms
                if t["taxonomy"] == "product_brand"
            ]

            print("Source categories:", len(categories))
            print("Local categories:", len(local_categories))

            print(
                "Matched categories:",
                sum(
                    t["slug"] in local_categories
                    for t in categories
                ),
            )

            print("Source brands:", len(brands))
            print("Local brands:", len(local_brands))

            print(
                "Matched brands:",
                sum(
                    t["slug"] in local_brands
                    for t in brands
                ),
            )

            print("\n=== CONFLICTING METADATA ===")

            if duplicates:
                for key, value in sorted(duplicates.items()):
                    print(f"{key}: {value}")
            else:
                print("None")

            print("\n[OK] Read-only catalog audit completed.")

    finally:
        await target.dispose()
        await engine.dispose()


if __name__ == "__main__":
    asyncio.run(main())