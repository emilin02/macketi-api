"""User migration rehearsal. Default: rollback. Never targets production."""
import argparse
import asyncio
import re
from collections import Counter
from getpass import getpass

import pymysql
from email_validator import validate_email, EmailNotValidError
from sqlalchemy import text, select
from sqlalchemy.ext.asyncio import create_async_engine, AsyncSession
from app.db.session import engine
from app.models.user import User, UserRole
from app.core.wordpress_passwords import is_wordpress_hash

TARGET = 'macketi_migration_test'
PLACEHOLDER = re.compile(r'vendor-(\d+)@migrated\.macketi\.local')
ALPHABET = './0123456789ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz'


def source_users():
    connection = pymysql.connect(host='127.0.0.1', port=3306, user='root',
        password=getpass('MySQL password: '), database='macketi_wordpress',
        charset='utf8mb4', cursorclass=pymysql.cursors.DictCursor)
    try:
        with connection.cursor() as cur:
            cur.execute('START TRANSACTION WITH CONSISTENT SNAPSHOT, READ ONLY')
            cur.execute('SELECT ID, user_email, user_pass, display_name FROM wp_users ORDER BY ID')
            users = cur.fetchall()
            cur.execute("SELECT user_id, meta_key, meta_value FROM wp_usermeta WHERE meta_key IN ('wp_capabilities','dokan_enable_selling','billing_phone')")
            metadata = {}
            for row in cur.fetchall():
                metadata.setdefault(row['user_id'], {}).setdefault(row['meta_key'], []).append(row['meta_value'])
            return users, metadata
    finally:
        connection.close()


def supported_hash(value):
    if not is_wordpress_hash(value):
        return False
    if value.startswith('$wp$'):
        return 4 <= int(value[7:9]) <= 14
    return 7 <= ALPHABET.index(value[3]) <= 20


async def migrate(users, metadata, apply):
    target = create_async_engine(engine.url.set(database=TARGET), echo=False, hide_parameters=True)
    stats = Counter()
    issues = []
    try:
        async with AsyncSession(target, expire_on_commit=False) as db:
            try:
                if await db.scalar(text('SELECT current_database()')) != TARGET:
                    raise RuntimeError('Unsafe target database')
                await db.execute(text('SELECT pg_advisory_xact_lock(73190201)'))
                await db.execute(text('''CREATE TABLE IF NOT EXISTS wordpress_user_map (
                    wordpress_id bigint PRIMARY KEY,
                    user_id integer NOT NULL UNIQUE REFERENCES users(id) ON DELETE RESTRICT,
                    migrated_at timestamptz NOT NULL DEFAULT now()
                )'''))
                local = (await db.scalars(select(User))).all()
                by_id = {u.id: u for u in local}
                by_email = {u.email.strip().lower(): u for u in local}
                placeholders = {int(m.group(1)): u for u in local if (m := PLACEHOLDER.fullmatch(u.email))}
                mapping = dict((await db.execute(text('SELECT wordpress_id, user_id FROM wordpress_user_map'))).all())
                emails = Counter((r['user_email'] or '').strip().lower() for r in users)
                for row in users:
                    wid = row['ID']
                    email = (row['user_email'] or '').strip().lower()
                    if wid in mapping:
                        stats['Already mapped'] += 1
                        continue
                    def issue(reason):
                        issues.append((wid, reason))
                        stats['Conflicts'] += 1
                    if wid == 296 and email.rsplit('@', 1)[0].endswith('.') and wid not in placeholders:
                        stats['Deferred invalid email'] += 1
                        print('WP ID 296: Deferred for verified email recovery')
                        continue
                    try:
                        validate_email(email, check_deliverability=False)
                    except EmailNotValidError:
                        issue('Invalid email'); continue
                    if len(email) > 255 or emails[email] != 1:
                        issue('Duplicate or oversized email'); continue
                    if not supported_hash(row['user_pass']):
                        issue('Unsupported password hash'); continue
                    existing = placeholders.get(wid)
                    if email in by_email and by_email[email] is not existing:
                        issue('Existing local email'); continue
                    if existing and (UserRole.ADMIN in existing.roles or existing.deleted_at is not None):
                        issue('Protected local account'); continue
                    meta = metadata.get(wid, {})
                    capabilities = meta.get('wp_capabilities', [])
                    roles = set(re.findall(r's:\d+:"([^"]+)";b:1;', capabilities[0])) if len(capabilities) == 1 else set()
                    selling = meta.get('dokan_enable_selling', [])
                    if len(capabilities) != 1 or len(selling) > 1:
                        issue('Ambiguous source metadata'); continue
                    vendor = existing is not None or ('seller' in roles and selling == ['yes'])
                    assigned = [UserRole.BUYER] + ([UserRole.VENDOR] if vendor else [])
                    # Never grant ADMIN. Hold source administrators and ambiguous vendor roles for review.
                    reviewed_buyer_ids = {4, 186, 190, 191, 254, 256, 259, 275, 292, 379, 380, 383, 384, 389}
                    reviewed_admin = (wid == 3 and existing is not None and existing.id == 60 and selling == ['yes'] and 'administrator' in roles)
                    reviewed_buyer = (wid in reviewed_buyer_ids and existing is None and not selling and roles in ({'vendedor'}, {'wcfm_vendor'}))
                    if ('administrator' in roles and not reviewed_admin) or (not existing and roles.intersection({'vendedor','wcfm_vendor'}) and not vendor and not reviewed_buyer):
                        issue('Role requires manual review'); continue
                    name = (row['display_name'] or '').strip() or None
                    if name and len(name) > 150:
                        issue('Display name too long'); continue
                    phones = meta.get('billing_phone', [])
                    phone = phones[0].strip() if len(phones) == 1 and phones[0] else None
                    if phone and len(phone) > 30:
                        phone = None
                        stats['Phone omitted for review'] += 1
                    if existing:
                        user = existing
                        user.email = email
                        user.password_hash = row['user_pass']
                        user.full_name = name
                        user.phone = phone
                        user.roles = assigned
                        user.email_verified = False
                        stats['Recovered vendors'] += 1
                    else:
                        user = User(email=email, password_hash=row['user_pass'], full_name=name,
                            phone=phone, roles=assigned, is_active=True, email_verified=False)
                        db.add(user)
                        stats['New users'] += 1
                    await db.flush()
                    await db.execute(text('INSERT INTO wordpress_user_map (wordpress_id,user_id) VALUES (:wid,:uid)'), {'wid':wid,'uid':user.id})
                    by_email[email] = user
                print('Source accounts:', len(users))
                for key, value in sorted(stats.items()):
                    print(f'{key}: {value}')
                for wid, reason in issues:
                    print(f'WP ID {wid}: {reason}')
                if apply and not issues:
                    await db.commit()
                    print('[OK] Migration committed to test clone.')
                else:
                    await db.rollback()
                    print('[OK] Rolled back. No user or mapping changes saved.')
                    if apply and issues:
                        print('[BLOCKED] Resolve conflicts before applying.')
                        raise SystemExit(2)
            except Exception:
                await db.rollback()
                raise
    finally:
        await target.dispose()
        await engine.dispose()


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument('--dry-run', action='store_true')
    mode.add_argument('--apply', action='store_true')
    args = parser.parse_args()
    try:
        asyncio.run(migrate(*source_users(), args.apply))
    except Exception as exc:
        # Avoid printing SQL parameters or source credentials in errors.
        print(f'[ERROR] {type(exc).__name__}; transaction not completed.')
        raise SystemExit(1) from None
