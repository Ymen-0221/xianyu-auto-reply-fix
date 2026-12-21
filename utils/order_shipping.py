"""Private per-order recipient snapshots. Never serialize them with orders or event streams."""
from datetime import datetime, timezone
import json
import secrets

from fastapi import HTTPException
from loguru import logger

from utils.order_recipient import LIMITS, MASK, clean


def initialize(cursor):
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


def capture(db, owner, account, order_id, fields, *, only_if_empty=False):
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
            if previous and (only_if_empty or previous == fields):
                return False
            # Keep coherent snapshots. Never combine a new address with somebody else's old phone.
            if previous and all(
                k in previous and (previous[k] == v or (MASK.search(v) and not MASK.search(previous[k])))
                for k, v in fields.items()
            ):
                return False
            latest = _record(fields)
            records.setdefault('first', latest)
            records['latest'] = latest
            _write(db, scope, records)
            return True
    except HTTPException as exc:
        if exc.status_code >= 500:
            logger.warning('收货信息读取失败，保留原记录')
    except Exception:
        logger.warning('收货信息保存失败，订单与发货流程继续')
    return False


def _view(revision, records, reveal):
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
    return {'revision': revision, 'records': out, 'revealed': reveal}


def view(db, owner, order_id, reveal=False):
    with db.lock:
        return _view(*_read(db, _scope(db, owner, order_id)), reveal)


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
        return _view(_write(db, scope, records), records, False)
