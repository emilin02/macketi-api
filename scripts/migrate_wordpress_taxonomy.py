"""Reconcile stores, categories and brands on the migration clone only."""
import argparse
import asyncio
from collections import Counter
from getpass import getpass

import pymysql
from sqlalchemy import text
from sqlalchemy.ext.asyncio import create_async_engine
from app.db.session import engine

TARGET = 'macketi_migration_test'


def source():
    conn = pymysql.connect(host='127.0.0.1', port=3306, user='root',
        password=getpass('MySQL password: '), database='macketi_wordpress',
        charset='utf8mb4', cursorclass=pymysql.cursors.DictCursor)
    try:
        with conn.cursor() as cur:
            cur.execute('START TRANSACTION WITH CONSISTENT SNAPSHOT, READ ONLY')
            cur.execute('''SELECT t.term_id, t.slug, t.name, tt.description,
                tt.parent, tt.taxonomy FROM wp_terms t JOIN wp_term_taxonomy tt
                ON tt.term_id=t.term_id WHERE tt.taxonomy IN ('product_cat','product_brand')''')
            terms = cur.fetchall()
            cur.execute('''SELECT DISTINCT u.ID FROM wp_users u JOIN wp_usermeta m
                ON m.user_id=u.ID WHERE m.meta_key IN
                ('dokan_store_name','dokan_enable_selling','dokan_profile_settings')''')
            owners = {r['ID'] for r in cur.fetchall()} - {1,433,544}
            return terms, owners
    finally:
        conn.close()


async def migrate(terms, owners, apply):
    target = create_async_engine(engine.url.set(database=TARGET), echo=False, hide_parameters=True)
    stats = Counter()
    issues = []
    try:
        async with target.connect() as conn:
            async with conn.begin() as tx:
                if await conn.scalar(text('SELECT current_database()')) != TARGET:
                    raise RuntimeError('Unsafe database')
                if await conn.scalar(text('SELECT version_num FROM alembic_version')) != 'b71c903ae214':
                    raise RuntimeError('Unexpected Alembic revision')
                await conn.execute(text('LOCK TABLE users, stores, categories, brands, wordpress_user_map, wordpress_store_map, wordpress_category_map, wordpress_brand_map IN SHARE ROW EXCLUSIVE MODE'))
                async def mapping(table, col, wid, tid):
                    rows = (await conn.execute(text(f'SELECT wordpress_id, {col} FROM {table} WHERE wordpress_id=:w OR {col}=:t'), {'w':wid,'t':tid})).all()
                    if rows:
                        if len(rows)!=1 or tuple(rows[0])!=(wid,tid):
                            issues.append((wid, f'{table}: mapping collision'))
                        else:
                            stats[f'{table} already mapped'] += 1
                    else:
                        await conn.execute(text(f'INSERT INTO {table}(wordpress_id,{col}) VALUES (:w,:t)'), {'w':wid,'t':tid})
                        stats[f'{table} new mappings'] += 1
                stores = (await conn.execute(text('''SELECT m.wordpress_id,s.id FROM wordpress_user_map m JOIN stores s ON s.owner_id=m.user_id WHERE s.deleted_at IS NULL'''))).all()
                if len(stores)!=len(owners) or {r[0] for r in stores}!=owners:
                    issues.append((0,'Store owner set differs from reviewed source'))
                else:
                    for wid, tid in stores:
                        await mapping('wordpress_store_map','store_id',wid,tid)
                cats = [r for r in terms if r['taxonomy']=='product_cat']
                brands = [r for r in terms if r['taxonomy']=='product_brand']
                local = {r.slug:r for r in (await conn.execute(text('SELECT id,slug,parent_id FROM categories'))).all()}
                cat_ids = {}
                for r in cats:
                    match = local.get(r['slug'])
                    if match is None:
                        issues.append((r['term_id'],'Category slug not found')); continue
                    cat_ids[r['term_id']] = match.id
                    await mapping('wordpress_category_map','category_id',r['term_id'],match.id)
                for r in cats:
                    match = local.get(r['slug'])
                    if match is None: continue
                    parent = r['parent']
                    if (parent and parent not in cat_ids) or match.parent_id != (cat_ids.get(parent) if parent else None):
                        issues.append((r['term_id'],'Category parent mismatch'))
                for r in brands:
                    wid = r['term_id']; slug = r['slug']; name = r['name']
                    if not slug or len(slug)>120 or not name or len(name)>150:
                        issues.append((wid,'Invalid brand fields')); continue
                    existing = (await conn.execute(text('SELECT id,name FROM brands WHERE slug=:slug'), {'slug':slug})).one_or_none()
                    if existing:
                        if existing.name != name:
                            issues.append((wid,'Brand name mismatch')); continue
                        tid = existing.id
                    else:
                        tid = await conn.scalar(text('''INSERT INTO brands(slug,name,description,is_active,created_at,updated_at)
                            VALUES (:slug,:name,:description,true,now(),now()) RETURNING id'''),
                            {'slug':slug,'name':name,'description':r['description'] or None})
                        stats['Brands created'] += 1
                    await mapping('wordpress_brand_map','brand_id',wid,tid)
                print('Database:', TARGET)
                print('Source stores:', len(owners))
                print('Source categories:',len(cats))
                print('Source brands:',len(brands))
                for key,value in sorted(stats.items()): print(f'{key}: {value}')
                print('Conflicts:',len(issues))
                for wid,reason in issues: print(f'WP ID {wid}: {reason}')
                if issues or not apply:
                    await tx.rollback()
                    print('[BLOCKED] Rolled back.' if issues else '[OK] Dry run rolled back.')
                else:
                    print('[OK] Transaction ready to commit.')
            if apply and not issues: print('[OK] Migration committed.')
        return 2 if issues else 0
    finally:
        await target.dispose()
        await engine.dispose()


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument('--dry-run',action='store_true')
    mode.add_argument('--apply',action='store_true')
    args = parser.parse_args()
    raise SystemExit(asyncio.run(migrate(*source(),args.apply)))
