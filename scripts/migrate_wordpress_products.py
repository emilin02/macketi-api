"""Reconcile WordPress products and simple offers in the migration clone."""
import argparse, asyncio, json
from collections import Counter, defaultdict
from decimal import Decimal, InvalidOperation
from getpass import getpass
import pymysql
from sqlalchemy import text
from sqlalchemy.ext.asyncio import create_async_engine
from app.db.session import engine

TARGET = 'macketi_migration_test'

def source():
    c = pymysql.connect(host='127.0.0.1', user='root', password=getpass('MySQL password: '), database='macketi_wordpress', charset='utf8mb4', cursorclass=pymysql.cursors.DictCursor)
    try:
        with c.cursor() as q:
            q.execute('START TRANSACTION WITH CONSISTENT SNAPSHOT, READ ONLY')
            q.execute("SELECT ID,post_author,post_name,post_title,post_content,post_excerpt,post_status FROM wp_posts WHERE post_type='product' ORDER BY ID")
            products=q.fetchall()
            q.execute("SELECT m.post_id,m.meta_key,m.meta_value FROM wp_postmeta m JOIN wp_posts p ON p.ID=m.post_id WHERE p.post_type='product' AND m.meta_key IN ('_price','_regular_price','_sale_price','_stock','_stock_status','_manage_stock','_sku','_backorders')")
            meta=defaultdict(lambda:defaultdict(set))
            for r in q.fetchall(): meta[r['post_id']][r['meta_key']].add(r['meta_value'])
            q.execute("SELECT r.object_id,t.term_id,t.slug,tt.taxonomy FROM wp_term_relationships r JOIN wp_term_taxonomy tt ON tt.term_taxonomy_id=r.term_taxonomy_id JOIN wp_terms t ON t.term_id=tt.term_id WHERE tt.taxonomy IN ('product_cat','product_brand','product_type')")
            terms=defaultdict(lambda:defaultdict(set))
            for r in q.fetchall(): terms[r['object_id']][r['taxonomy']].add(r['slug'] if r['taxonomy']=='product_type' else r['term_id'])
            return products,meta,terms
    finally: c.close()

def money(v):
    try:
        d=Decimal(v)
        return d if d.is_finite() and 0<d<=Decimal('9999999999.99') and d==d.quantize(Decimal('.01')) else None
    except (InvalidOperation,TypeError,ValueError): return None

def stock_quantity(value):
    try:
        d = Decimal(value)
        if d.is_finite() and 0 <= d <= 2147483647 and d == d.to_integral_value():
            return int(d)
    except (InvalidOperation, TypeError, ValueError):
        pass
    return None

async def migrate(products,meta,terms,apply):
    target=create_async_engine(engine.url.set(database=TARGET),echo=False,hide_parameters=True)
    stats=Counter(); conflicts=[]
    try:
        async with target.connect() as c:
            async with c.begin() as tx:
                async def run(sql,**kw): return await c.execute(text(sql),kw)
                async def scalar(sql,**kw): return (await run(sql,**kw)).scalar_one_or_none()
                if await scalar('SELECT current_database()')!=TARGET: raise RuntimeError('Unsafe database')
                await run('LOCK TABLE products,offers,stores,wordpress_product_map,wordpress_offer_map,wordpress_store_map,wordpress_category_map,wordpress_brand_map,wordpress_catalog_issues IN SHARE ROW EXCLUSIVE MODE')
                async def mapping(kind): return dict((await run(f'SELECT wordpress_id,{kind}_id FROM wordpress_{kind}_map')).all())
                maps={k:await mapping(k) for k in ('store','category','brand','product','offer')}
                async def issue(w,code,details):
                    stats['Issue '+code]+=1
                    await run('INSERT INTO wordpress_catalog_issues(wordpress_id,issue_code,details) VALUES (:w,:code,:details) ON CONFLICT (wordpress_id,issue_code) DO NOTHING',w=w,code=code,details=json.dumps(details,ensure_ascii=False,default=str))
                async def bind(k,w,i):
                    if maps[k].get(w)==i: return
                    if w in maps[k] or i in maps[k].values(): raise RuntimeError('Mapping collision')
                    await run(f'INSERT INTO wordpress_{k}_map(wordpress_id,{k}_id) VALUES (:w,:i)',w=w,i=i)
                    maps[k][w]=i
                slugs=Counter(r['post_name'] for r in products)
                for r in products:
                    w=r['ID']; slug=r['post_name']; name=r['post_title']; m=meta[w]; t=terms[w]; store=maps['store'].get(r['post_author'])
                    if not slug or len(slug)>200 or slugs[slug]!=1 or not name or len(name)>255 or not store:
                        await issue(w,'IDENTITY_REVIEW',{'slug':slug,'name':name,'author':r['post_author']}); continue
                    p=(await run('SELECT id,name,category_id,brand_id FROM products WHERE slug=:s',s=slug)).one_or_none()
                    if p and p.name.strip()!=name.strip():
                        await issue(w,'NAME_MISMATCH',{'source':name,'local':p.name}); continue
                    if w in maps['product'] and (not p or p.id!=maps['product'][w]): conflicts.append((w,'Product mapping changed')); continue
                    cats=sorted(t['product_cat']); brands=sorted(t['product_brand'])
                    if any(x not in maps['category'] for x in cats) or any(x not in maps['brand'] for x in brands): conflicts.append((w,'Missing taxonomy map')); continue
                    cat=maps['category'][cats[0]] if len(cats)==1 else None
                    brand=maps['brand'][brands[0]] if len(brands)==1 else None
                    if len(cats)>1: await issue(w,'MULTIPLE_CATEGORIES',cats)
                    if len(brands)>1: await issue(w,'MULTIPLE_BRANDS',brands)
                    if p:
                        pid=p.id
                        offers=(await run('SELECT id,status FROM offers WHERE product_id=:p AND store_id=:s AND deleted_at IS NULL',p=pid,s=store)).all()
                        if len(offers)>1: conflicts.append((w,'Multiple local offers')); continue
                        if not offers and w not in maps['product']:
                            other=await scalar('SELECT count(*) FROM offers WHERE product_id=:p AND deleted_at IS NULL',p=pid)
                            if other: await issue(w,'STORE_MISMATCH',{'store':store}); continue
                        stats['Existing products']+=1
                    else:
                        pid=await scalar("INSERT INTO products(slug,name,description,short_description,category_id,brand_id,is_active,approval_status,rating_avg,rating_count,created_at,updated_at) VALUES (:slug,:name,:desc,:short,:cat,:brand,false,'PENDING',0,0,now(),now()) RETURNING id",slug=slug,name=name,desc=r['post_content'],short=r['post_excerpt'],cat=cat,brand=brand)
                        offers=[]; stats['New products']+=1
                    await bind('product',w,pid)
                    if r['post_status']!='publish': await run('UPDATE products SET is_active=false WHERE id=:p',p=pid)
                    if brand is not None:
                        if p and p.brand_id not in (None,brand): await issue(w,'BRAND_MISMATCH',brands)
                        else: await run('UPDATE products SET brand_id=:b WHERE id=:p AND brand_id IS NULL',b=brand,p=pid)
                    if cat is not None and p and p.category_id not in (None,cat): await issue(w,'CATEGORY_MISMATCH',cats)
                    elif cat is not None: await run('UPDATE products SET category_id=:b WHERE id=:p AND category_id IS NULL',b=cat,p=pid)
                    if offers: await bind('offer',w,offers[0].id)
                    elif w in maps['offer']: conflicts.append((w,'Offer mapping changed')); continue
                    prices=m['_price']; price=money(next(iter(prices))) if len(prices)==1 else None
                    def one(k): return next(iter(m[k])) if len(m[k])==1 else None
                    reason=None; stock=0; unlimited=False
                    if t['product_type']!={'simple'}: reason='VARIABLE_OR_UNKNOWN_TYPE'
                    elif price is None: reason='PRICE_REVIEW'
                    elif any(len(v)>1 for v in m.values()): reason='METADATA_CONFLICT'
                    elif one('_backorders') not in (None,'','no'): reason='BACKORDERS_REVIEW'
                    elif one('_manage_stock')=='yes':
                        try:
                            quantity = stock_quantity(one('_stock'))
                            if quantity is None: raise ValueError('Invalid stock')
                            stock = quantity
                        except ValueError: reason='STOCK_REVIEW'
                    elif one('_manage_stock')=='no': unlimited=True
                    else: reason='STOCK_REVIEW'
                    if one('_stock_status') not in ('instock','outofstock'): reason=reason or 'STOCK_STATUS_REVIEW'
                    if one('_sku') and len(one('_sku'))>80: reason=reason or 'SKU_REVIEW'
                    if len(prices)>1: await issue(w,'PRICE_CONFLICT',sorted(prices,key=str))
                    if reason:
                        await issue(w,reason,{'type':sorted(t['product_type']),'metadata':{k:sorted(v,key=str) for k,v in m.items()}})
                        if offers: await run("UPDATE offers SET status='PAUSED' WHERE id=:i AND status!='ARCHIVED'",i=offers[0].id)
                        stats['Deferred offers']+=1; continue
                    status='PAUSED' if r['post_status']!='publish' else ('OUT_OF_STOCK' if one('_stock_status')=='outofstock' or (not unlimited and stock==0) else 'ACTIVE')
                    regular=money(one('_regular_price')); compare=regular if regular and regular>price else None
                    if offers:
                        await run("UPDATE offers SET price=:price,compare_price=:compare,stock=:stock,stock_unlimited=:unlimited,sku=:sku,status=CASE WHEN status='PAUSED' THEN status ELSE CAST(:status AS offer_status) END,updated_at=now() WHERE id=:i AND status!='ARCHIVED'",price=price,compare=compare,stock=stock,unlimited=unlimited,sku=one('_sku') or None,status=status,i=offers[0].id)
                        stats['Existing simple offers']+=1
                    else:
                        oid=await scalar("INSERT INTO offers(product_id,store_id,price,compare_price,stock,stock_unlimited,sku,status,condition,requires_prescription,created_at,updated_at) VALUES (:p,:s,:price,:compare,:stock,:unlimited,:sku,CAST(:status AS offer_status),'NEW',false,now(),now()) RETURNING id",p=pid,s=store,price=price,compare=compare,stock=stock,unlimited=unlimited,sku=one('_sku') or None,status='PAUSED')
                        await bind('offer',w,oid); stats['New simple offers (paused)']+=1
                print('Database:',TARGET,'\nSource products:',len(products))
                for k,v in sorted(stats.items()): print(f'{k}: {v}')
                print('Product mappings:',len(maps['product']),'\nOffer mappings:',len(maps['offer']))
                print('Blocking conflicts:',len(conflicts))
                for item in conflicts: print(item)
                if apply and not conflicts: await tx.commit(); print('[OK] Committed')
                else: await tx.rollback(); print('[OK] Rolled back')
                if conflicts: raise SystemExit(2)
    finally: await target.dispose(); await engine.dispose()

if __name__=='__main__':
    parser=argparse.ArgumentParser(description=__doc__); g=parser.add_mutually_exclusive_group(required=True); g.add_argument('--dry-run',action='store_true'); g.add_argument('--apply',action='store_true'); args=parser.parse_args()
    asyncio.run(migrate(*source(),args.apply))
