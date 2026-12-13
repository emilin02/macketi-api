"""Import WooCommerce variations into the migration clone, always paused."""
import argparse, asyncio, json, re
from collections import Counter, defaultdict
from getpass import getpass
import pymysql
from sqlalchemy import text
from sqlalchemy.ext.asyncio import create_async_engine
from app.db.session import engine
from scripts.migrate_wordpress_products import money, stock_quantity

TARGET = 'macketi_migration_test'

def source():
    c = pymysql.connect(host='127.0.0.1', user='root', password=getpass('MySQL password: '), database='macketi_wordpress', charset='utf8mb4', cursorclass=pymysql.cursors.DictCursor)
    try:
        with c.cursor() as q:
            q.execute('START TRANSACTION WITH CONSISTENT SNAPSHOT, READ ONLY')
            q.execute("SELECT ID,post_parent,post_author,post_status,post_type FROM wp_posts WHERE post_type IN ('product','product_variation')")
            posts = {r['ID']:r for r in q.fetchall()}
            q.execute("SELECT m.post_id,m.meta_key,m.meta_value FROM wp_postmeta m JOIN wp_posts p ON p.ID=m.post_id WHERE p.post_type IN ('product','product_variation') AND (LEFT(m.meta_key,10)='attribute_' OR m.meta_key IN ('_price','_regular_price','_stock','_manage_stock','_stock_status','_backorders','_sku','_product_attributes'))")
            meta=defaultdict(lambda:defaultdict(set))
            for r in q.fetchall(): meta[r['post_id']][r['meta_key']].add(r['meta_value'])
            q.execute('SELECT attribute_name,attribute_label FROM wp_woocommerce_attribute_taxonomies')
            attrs={r['attribute_name']:r['attribute_label'] for r in q.fetchall()}
            q.execute("SELECT tt.taxonomy,t.slug,t.name FROM wp_terms t JOIN wp_term_taxonomy tt ON t.term_id=tt.term_id WHERE LEFT(tt.taxonomy,3)='pa_'")
            labels={(r['taxonomy'][3:],r['slug']):r['name'] for r in q.fetchall()}
            q.execute("SELECT r.object_id,tt.taxonomy,t.slug,t.name FROM wp_term_relationships r JOIN wp_term_taxonomy tt ON tt.term_taxonomy_id=r.term_taxonomy_id JOIN wp_terms t ON t.term_id=tt.term_id WHERE LEFT(tt.taxonomy,3)='pa_'")
            for r in q.fetchall():
                meta[r['object_id']]['parent_option_'+r['taxonomy'][3:]].add(r['slug'])
            return posts,meta,attrs,labels
    finally: c.close()

def one(m,k):
    return next(iter(m[k])) if len(m[k])==1 else None

async def migrate(posts,meta,attrs,labels,apply):
    target=create_async_engine(engine.url.set(database=TARGET),echo=False,hide_parameters=True)
    stats=Counter()
    try:
        async with target.connect() as c:
            async with c.begin() as tx:
                async def run(sql,**kw): return await c.execute(text(sql),kw)
                async def scalar(sql,**kw): return (await run(sql,**kw)).scalar_one_or_none()
                if await scalar('SELECT current_database()')!=TARGET or await scalar('SELECT version_num FROM alembic_version')!='c82d149ab306': raise RuntimeError('Wrong database or revision')
                await run('LOCK TABLE offers,products,attributes,attribute_values,offer_variants,offer_variant_attribute_values,wordpress_variation_map,wordpress_product_map,wordpress_offer_map,wordpress_store_map,wordpress_catalog_issues IN SHARE ROW EXCLUSIVE MODE')
                async def issue(w,code,details):
                    stats[code]+=1
                    await run('INSERT INTO wordpress_catalog_issues(wordpress_id,issue_code,details) VALUES (:w,:code,:d) ON CONFLICT (wordpress_id,issue_code) DO NOTHING',w=w,code=code,d=json.dumps(details,ensure_ascii=False,default=str))
                async def attribute(slug,label):
                    if not slug or len(slug)>60 or not label or len(label)>80: raise RuntimeError('Invalid attribute')
                    aid=await scalar('SELECT id FROM attributes WHERE slug=:s',s=slug)
                    if aid is None:
                        aid=await scalar('INSERT INTO attributes(slug,name,position,is_active) VALUES (:s,:n,0,true) RETURNING id',s=slug,n=label); stats['New attributes']+=1
                    return aid
                for s,n in sorted(attrs.items()): await attribute(s,n)
                groups=defaultdict(list)
                for w,p in posts.items():
                    if p['post_type']=='product_variation': groups[p['post_parent']].append(w)
                stats['Source variations']=sum(map(len,groups.values())); stats['Source parents']=len(groups)
                for parent,ids in sorted(groups.items()):
                    p=posts.get(parent); pm=meta[parent]
                    pid=await scalar('SELECT product_id FROM wordpress_product_map WHERE wordpress_id=:w',w=parent)
                    sid=await scalar('SELECT store_id FROM wordpress_store_map WHERE wordpress_id=:w',w=p['post_author']) if p else None
                    oid=await scalar('SELECT offer_id FROM wordpress_offer_map WHERE wordpress_id=:w',w=parent)
                    prices=[money(one(meta[w],'_price')) for w in ids]; prices=[v for v in prices if v is not None]
                    for w in ids:
                        await issue(w,'VARIANT_SOURCE_SNAPSHOT',{'parent':parent,'status':posts[w]['post_status'],'metadata':{k:sorted(v,key=str) for k,v in meta[w].items()},'parent_metadata':{k:sorted(v,key=str) for k,v in pm.items()}})
                    if not p or not pid or not sid or (oid is None and not prices):
                        await issue(parent,'VARIANT_PARENT_REVIEW',ids); stats['Deferred variations']+=len(ids); continue
                    if oid is None:
                        if await scalar('SELECT count(*) FROM offers WHERE product_id=:p AND store_id=:s',p=pid,s=sid): raise RuntimeError('Unmapped parent offer exists')
                        oid=await scalar("INSERT INTO offers(product_id,store_id,price,stock,stock_unlimited,status,condition,requires_prescription,requires_variant,created_at,updated_at) VALUES (:p,:s,:price,0,false,'PAUSED','NEW',false,true,now(),now()) RETURNING id",p=pid,s=sid,price=min(prices))
                        await run('INSERT INTO wordpress_offer_map(wordpress_id,offer_id) VALUES (:w,:o)',w=parent,o=oid); stats['New parent offers']+=1
                    row=(await run('SELECT product_id,store_id,status,deleted_at FROM offers WHERE id=:o',o=oid)).one()
                    if row.product_id!=pid or row.store_id!=sid or row.deleted_at is not None or row.status=='ARCHIVED': raise RuntimeError('Parent offer mismatch or archived')
                    parent_stock=stock_quantity(one(pm,'_stock'))
                    parent_manage=one(pm,'_manage_stock')
                    parent_valid=parent_manage=='yes' and parent_stock is not None and one(pm,'_backorders') in (None,'','no') and len(pm['_backorders'])<=1 and one(pm,'_stock_status') in ('instock','outofstock')
                    if not await scalar('SELECT count(*) FROM offer_variants WHERE offer_id=:o',o=oid):
                        await run("UPDATE offers SET requires_variant=true,status='PAUSED',stock=:stock,stock_unlimited=false WHERE id=:o",o=oid,stock=parent_stock if parent_valid else 0)
                    combos=defaultdict(list)
                    for w in sorted(ids):
                        m=meta[w]; pairs={}; bad=False; wildcards=set()
                        for k,vs in sorted(m.items()):
                            if not k.startswith('attribute_'): continue
                            s=k[10:]; s=s[3:] if s.startswith('pa_') else s
                            v=one(m,k)
                            if v is None or not s or len(s)>60 or len(v)>60 or (s in pairs and pairs[s]!=v): bad=True; continue
                            pairs[s]=v
                            if v=='': wildcards.add(s)
                        key=json.dumps(sorted(pairs.items()),ensure_ascii=False,separators=(',',':'))
                        combos[key].append(w)
                        if wildcards: await issue(w,'VARIANT_WILDCARD_REVIEW',{'attributes':sorted(wildcards),'parent_options':{s:sorted(pm['parent_option_'+s]) for s in sorted(wildcards)}})
                        if bad or not pairs: await issue(w,'VARIANT_ATTRIBUTE_REVIEW',{k:sorted(v,key=str) for k,v in m.items() if k.startswith('attribute_')})
                        price=money(one(m,'_price')); regular=money(one(m,'_regular_price')); stock=stock_quantity(one(m,'_stock')); mode='UNKNOWN'
                        if one(m,'_manage_stock')=='yes' and stock is not None: mode='OWN'
                        elif one(m,'_manage_stock')=='no' and parent_valid: mode='PARENT'
                        elif one(m,'_manage_stock')=='no' and parent_manage=='no': mode='UNLIMITED'
                        if mode=='UNKNOWN' or one(m,'_backorders')!='no' or one(m,'_stock_status') not in ('instock','outofstock'): await issue(w,'VARIANT_STOCK_REVIEW', {k:sorted(v,key=str) for k,v in m.items() if k.startswith('_')})
                        if price is None: await issue(w,'VARIANT_PRICE_REVIEW',sorted(m['_price'],key=str))
                        sku=one(m,'_sku') or None
                        if sku and len(sku)>80: await issue(w,'VARIANT_SKU_REVIEW',sku); sku=None
                        vid=await scalar('SELECT variant_id FROM wordpress_variation_map WHERE wordpress_id=:w',w=w)
                        if vid is None:
                            vid=await scalar("INSERT INTO offer_variants(offer_id,price,compare_price,sku,stock,stock_mode,status,combination_key) VALUES (:o,:p,:cp,:sku,:stock,:mode,'PAUSED',:key) RETURNING id",o=oid,p=price,cp=regular if price and regular and regular>price else None,sku=sku,stock=stock if mode=='OWN' else 0,mode=mode,key=key)
                            await run('INSERT INTO wordpress_variation_map(wordpress_id,variant_id) VALUES (:w,:v)',w=w,v=vid); stats['New variations']+=1
                        else:
                            existing=(await run('SELECT offer_id,combination_key FROM offer_variants WHERE id=:v',v=vid)).one()
                            if existing.offer_id!=oid or existing.combination_key!=key: raise RuntimeError('Variation mapping changed')
                            stats['Existing variations']+=1
                        for s,v in sorted(pairs.items()):
                            if v=='': continue
                            aid=await attribute(s,attrs.get(s,s))
                            value=labels.get((s,v),v)
                            if len(value)>120: await issue(w,'VARIANT_ATTRIBUTE_LABEL_REVIEW',value); continue
                            av=await scalar('SELECT id FROM attribute_values WHERE attribute_id=:a AND slug=:s',a=aid,s=v)
                            if av is None:
                                av=await scalar('INSERT INTO attribute_values(attribute_id,slug,value,position) VALUES (:a,:s,:v,0) RETURNING id',a=aid,s=v,v=value); stats['New attribute values']+=1
                            await run('INSERT INTO offer_variant_attribute_values(variant_id,attribute_value_id) VALUES (:v,:a) ON CONFLICT DO NOTHING',v=vid,a=av)
                        stats['Stock mode '+mode]+=1
                    for key,ws in combos.items():
                        if len(ws)>1:
                            for w in ws: await issue(w,'VARIANT_DUPLICATE_COMBINATION',ws)
                print('Database:',TARGET)
                for k,v in sorted(stats.items()): print(f'{k}: {v}')
                print('Variation mappings:',await scalar('SELECT count(*) FROM wordpress_variation_map'))
                if apply: await tx.commit(); print('[OK] Committed')
                else: await tx.rollback(); print('[OK] Rolled back')
    finally: await target.dispose(); await engine.dispose()

if __name__=='__main__':
    parser=argparse.ArgumentParser(description=__doc__); g=parser.add_mutually_exclusive_group(required=True); g.add_argument('--dry-run',action='store_true'); g.add_argument('--apply',action='store_true'); args=parser.parse_args()
    asyncio.run(migrate(*source(),args.apply))
