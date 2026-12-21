"""Private per-order recipient snapshots. Never serialize them with orders or event streams."""
import asyncio
from contextlib import asynccontextmanager
from datetime import datetime, timezone
import json
import secrets

from fastapi import HTTPException
from loguru import logger

from utils.order_recipient import LIMITS, MASK, clean


# The first successful send closes the window even when platform confirmation
# is disabled or pending. Never reopen it on a refund or a stale status update.
_SHIPPED = "('partial_success','partial_pending_finalize','shipped','completed','delivered','success')"
_PENDING = ('pending_ship', 'pending_payment')
_sending = set()


def initialize(cursor):
    if 'shipping_closed' not in {r[1] for r in cursor.execute('PRAGMA table_info(orders)')}:
        cursor.execute('ALTER TABLE orders ADD COLUMN shipping_closed INTEGER NOT NULL DEFAULT 0')
        cursor.execute(f"""UPDATE orders SET shipping_closed=1 WHERE order_status IN {_SHIPPED}
            OR pre_refund_status IN {_SHIPPED} OR EXISTS (
                SELECT 1 FROM delivery_finalization_states f WHERE f.order_id=orders.order_id)""")
    for name, event, condition in (
        ('status_insert', 'INSERT ON orders', f'NEW.order_status IN {_SHIPPED}'),
        ('status_update', 'UPDATE OF order_status ON orders', f'NEW.order_status IN {_SHIPPED}'),
        ('sent_insert', 'INSERT ON delivery_finalization_states', '1'),
        ('sent_update', 'UPDATE ON delivery_finalization_states', '1'),
    ):
        cursor.execute(f"""CREATE TRIGGER IF NOT EXISTS shipping_{name} AFTER {event}
            WHEN {condition} BEGIN
                UPDATE orders SET shipping_closed=1 WHERE order_id=NEW.order_id AND shipping_closed=0;
            END""")
    cursor.execute("""CREATE TABLE IF NOT EXISTS order_shipping (
        owner INTEGER NOT NULL, account TEXT NOT NULL, order_id TEXT NOT NULL PRIMARY KEY,
        revision TEXT NOT NULL, encrypted TEXT NOT NULL
    )""")
    cursor.execute('CREATE INDEX IF NOT EXISTS idx_shipping_account ON order_shipping(account,owner)')
    for suffix, event, condition, predicate in [
        ('order_delete', 'DELETE ON orders', '', 'order_id=OLD.order_id'),
        ('order_move', 'UPDATE OF cookie_id,order_id ON orders',
         'WHEN OLD.cookie_id IS NOT NEW.cookie_id OR OLD.order_id IS NOT NEW.order_id', 'order_id=OLD.order_id'),
        ('account_delete', 'DELETE ON cookies', '', 'account=OLD.id'),
        ('account_move', 'UPDATE OF user_id ON cookies', 'WHEN OLD.user_id IS NOT NEW.user_id', 'account=OLD.id'),
        ('owner_delete', 'DELETE ON users', '', 'owner=OLD.id'),
    ]:
        cursor.execute(f'''CREATE TRIGGER IF NOT EXISTS shipping_{suffix} AFTER {event} {condition}
            BEGIN DELETE FROM order_shipping WHERE {predicate}; END''')


def owner_for(db, account, expected):
    """Pin the owner before waiting on a platform request, even for a temporary instance."""
    if expected is not None:
        return expected
    try:
        with db.lock:
            row = db.conn.execute('SELECT user_id FROM cookies WHERE id=?', (account,)).fetchone()
            return row[0] if row else None
    except Exception:
        return None


def _scope(db, uid, order_id):
    row = db.conn.execute('''SELECT c.id FROM orders o JOIN cookies c ON c.id=o.cookie_id
                             WHERE o.order_id=? AND c.user_id=?''', (order_id, uid)).fetchone()
    if not row:
        raise HTTPException(404, '订单不存在或无权访问')
    if not db.access.allows(uid, 'orders'):
        raise HTTPException(403, '没有订单管理权限')
    return uid, row[0], order_id


def _read(db, scope):
    row = db.conn.execute('''SELECT revision,encrypted FROM order_shipping
        WHERE owner=? AND account=? AND order_id=?''', scope).fetchone()
    if not row:
        return '', {}
    try:
        if not db._is_encrypted_secret(row[1]):
            raise ValueError
        doc = json.loads(db._decrypt_secret(row[1]))
        if doc['scope'] != list(scope) or not isinstance(doc['records'], dict):
            raise ValueError
        return row[0], doc['records']
    except (TypeError, ValueError, KeyError):
        raise HTTPException(503, '收货信息无法读取，请联系管理员核对数据加密配置') from None


def _write(db, scope, records):
    if not records:
        db.conn.execute('DELETE FROM order_shipping WHERE owner=? AND account=? AND order_id=?', scope)
        return ''
    revision = secrets.token_hex(12)
    encrypted = db._encrypt_secret(json.dumps({'scope': scope, 'records': records}, ensure_ascii=False))
    if not db._is_encrypted_secret(encrypted):
        raise RuntimeError('收货信息加密失败')
    db.conn.execute('''INSERT INTO order_shipping(owner,account,order_id,revision,encrypted)
        VALUES(?,?,?,?,?) ON CONFLICT(order_id) DO UPDATE SET revision=excluded.revision,encrypted=excluded.encrypted
        WHERE owner=excluded.owner AND account=excluded.account''', (*scope, revision, encrypted))
    return revision


def _record(fields):
    return {'at': datetime.now(timezone.utc).isoformat(timespec='seconds'), 'fields': fields}


def _validate(data):
    if not isinstance(data, dict) or data.keys() - LIMITS.keys():
        raise HTTPException(400, '请检查收货信息字段')
    result = {}
    for k, v in data.items():
        if not isinstance(v, str):
            raise HTTPException(400, '请填写文本')
        if not v.strip():
            continue
        result[k] = clean(k, v)
        if not result[k]:
            raise HTTPException(400, '请检查手机号格式' if k == 'phone' else '请检查姓名或收货地址')
    if not result:
        raise HTTPException(400, '请至少填写一项收货信息')
    return result


def _closed(db, scope):
    row = db.conn.execute("""SELECT shipping_closed OR EXISTS (
        SELECT 1 FROM delivery_finalization_states f WHERE f.order_id=o.order_id)
        FROM orders o WHERE o.cookie_id=? AND o.order_id=?""", scope[1:]).fetchone()
    return not row or bool(row[0])


def _retain_previous(previous, fields):
    # Don't replace a complete observation with a subset or the same fields masked.
    return bool(previous) and all(
        k in previous and (previous[k] == v or (MASK.search(v) and not MASK.search(previous[k])))
        for k, v in fields.items()
    )


def capture(db, owner, account, order_id, fields, *, only_if_empty=False, status=None):
    """Called after a successful order write. A failed capture must not interrupt delivery."""
    if not owner or not fields:
        return False
    try:
        with db.lock, db.conn:
            scope = _scope(db, owner, order_id)
            if scope[1] != account:
                return False
            fields = _validate(fields)
            _, records = _read(db, scope)
            previous = records.get('latest', {}).get('fields', {})
            if only_if_empty and previous:
                return False
            observed = _record(fields)
            changed = False
            if not _retain_previous(previous, fields):
                records.setdefault('first', observed)
                records['latest'] = observed
                changed = True
            # Status must come from this observation. A previous local pending
            # status alone cannot prove that a newly seen address predates shipment.
            if (status in _PENDING and scope not in _sending and not _closed(db, scope)):
                before = records.get('pre_ship', {}).get('fields', {})
                if not _retain_previous(before, fields):
                    records['pre_ship'] = observed
                    changed = True
            if not changed:
                return False
            _write(db, scope, records)
            return True
    except HTTPException as exc:
        if exc.status_code >= 500:
            logger.warning('收货信息读取失败，保留原记录')
    except Exception:
        logger.warning('收货信息保存失败，订单与发货流程继续')
    return False


@asynccontextmanager
async def sending(live, order_id):
    """Observe before the first send, then keep concurrent refreshes out until its outcome."""
    scope = None
    try:
        from db_manager import db_manager as db
        account = live.cookie_id
        owner = owner_for(db, account, getattr(live, 'user_id', None))
        oid = str(order_id or '')
        with db.lock:
            candidate = _scope(db, owner, oid)
            eligible = (candidate[1] == account and candidate not in _sending and not _closed(db, candidate))
        if eligible:
            # A detail page just read for the same payment can be reused. Remote
            # failures must not consume the remaining delivery time indefinitely.
            if getattr(live, 'cookies_str', None) and not recently_checked(live, candidate):
                try:
                    await asyncio.wait_for(live.fetch_order_detail_info(
                        oid, force_refresh=True, shipping_only=True), timeout=12)
                except Exception:
                    logger.warning('未能刷新发货前收货信息，保留已有记录')
            with db.lock:
                if (candidate == _scope(db, owner, oid) and candidate not in _sending
                        and not _closed(db, candidate)):
                    scope = candidate
                    _sending.add(scope)
    except Exception:
        logger.debug('本次未能核实发货前收货信息')
    try:
        yield
        # Only a successful send closes the window. A retry may observe a new address.
        if scope:
            try:
                with db.lock, db.conn:
                    db.conn.execute("""UPDATE orders SET shipping_closed=1
                        WHERE cookie_id=? AND order_id=? AND EXISTS (
                        SELECT 1 FROM cookies WHERE id=orders.cookie_id AND user_id=?)""",
                        (account, oid, owner))
            except Exception:
                logger.warning('记录发货边界失败，将由订单状态或发货进度补记')
    finally:
        if scope:
            _sending.discard(scope)


def remember_check(live, owner, order_id):
    live._last_recipient_check = ((owner, live.cookie_id, str(order_id)), asyncio.get_running_loop().time())


def recently_checked(live, scope):
    last, when = getattr(live, '_last_recipient_check', (None, 0))
    return last == scope and 0 <= asyncio.get_running_loop().time() - when < 10


def _view(revision, records, reveal, closed):
    out = {}
    for source, record in records.items():
        if source == 'first' and record == records['latest']:
            continue
        fields = record['fields']
        if not reveal:
            fields = {k: ('****' + v[-4:] if k == 'phone' and len(v) >= 9 else '已隐藏')
                      for k, v in fields.items()}
        out[source] = {'at': record['at'], 'fields': fields,
                       'masked': any(MASK.search(v) for v in record['fields'].values())}
    return {'revision': revision, 'records': out, 'revealed': reveal, 'closed': closed,
            'pre_ship_is_latest': 'pre_ship' in records and records['pre_ship'] == records.get('latest')}


def view(db, owner, order_id, reveal=False):
    with db.lock:
        scope = _scope(db, owner, order_id)
        return _view(*_read(db, scope), reveal, _closed(db, scope))


def change(db, owner, order_id, payload):
    """Manual data is local only and never overwrites an observation from the platform."""
    if not isinstance(payload, dict) or payload.keys() - {'revision', 'action', 'fields'}:
        raise HTTPException(400, '请求格式错误')
    with db.lock, db.conn:
        scope = _scope(db, owner, order_id)
        revision, records = _read(db, scope)
        if payload.get('revision') != revision:
            raise HTTPException(409, '记录已变化，请重新打开订单详情后核对')
        action = payload.get('action')
        if action == 'save':
            records['manual'] = _record(_validate(payload.get('fields')))
        elif action == 'remove_manual':
            records.pop('manual', None)
        elif action == 'clear':
            records.clear()
        else:
            raise HTTPException(400, '未知操作')
        return _view(_write(db, scope, records), records, False, _closed(db, scope))
