"""Account and item scoped SKU delivery. No inventory is reserved by the editor or simulator."""
import asyncio
import json
import time
from typing import Literal
from urllib.parse import urlsplit

from loguru import logger
from pydantic import BaseModel, ConfigDict, Field, StrictBool, StrictInt, model_validator

from utils.external_delivery import evaluate_rule_trigger_access
from utils.notification_dispatcher import dispatch_account_notifications
from utils.product_sku import MAX_SKU_COMBINATIONS
from utils.ai_item_context import _price


def initialize(cursor):
    cursor.execute('''CREATE TABLE IF NOT EXISTS sku_delivery (
        owner INTEGER NOT NULL, account TEXT NOT NULL, item TEXT NOT NULL,
        version INTEGER NOT NULL, active INTEGER NOT NULL, config TEXT NOT NULL,
        PRIMARY KEY(owner, account, item))''')
    cursor.execute('''CREATE INDEX IF NOT EXISTS idx_sku_delivery_item
        ON sku_delivery(account,item) WHERE active=1''')
    cursor.execute('''CREATE TABLE IF NOT EXISTS sku_catalog (
        owner INTEGER NOT NULL, account TEXT NOT NULL, item TEXT NOT NULL,
        specs TEXT NOT NULL, PRIMARY KEY(owner, account, item))''')
    if 'prices' not in {r[1] for r in cursor.execute('PRAGMA table_info(sku_catalog)')}:
        cursor.execute("ALTER TABLE sku_catalog ADD COLUMN prices TEXT NOT NULL DEFAULT '[]'")
    cursor.execute('''CREATE TABLE IF NOT EXISTS sku_alerts (
        owner INTEGER NOT NULL, account TEXT NOT NULL, item TEXT NOT NULL, kind TEXT NOT NULL,
        identity TEXT NOT NULL, message TEXT NOT NULL, created INTEGER NOT NULL,
        retry INTEGER NOT NULL DEFAULT 0, sent INTEGER NOT NULL DEFAULT 0,
        PRIMARY KEY(owner, account, item, kind, identity))''')
    for suffix, event, condition in [('delete','DELETE',''), ('transfer','UPDATE OF user_id','WHEN OLD.user_id IS NOT NEW.user_id')]:
        cursor.execute(f'''CREATE TRIGGER IF NOT EXISTS sku_cookie_{suffix} AFTER {event} ON cookies
            {condition} BEGIN
                DELETE FROM sku_delivery WHERE account=OLD.id;
                DELETE FROM sku_catalog WHERE account=OLD.id;
                DELETE FROM sku_alerts WHERE account=OLD.id;
            END''')


class Spec(BaseModel):
    model_config = ConfigDict(extra='forbid', str_strip_whitespace=True)
    name: str = Field(min_length=1, max_length=60)
    value: str = Field(min_length=1, max_length=150)


def signature(specs):
    if not specs or len(specs) > 2:
        raise ValueError('需要一组或两组完整的规格名称和值')
    key = tuple(sorted((s.name, s.value) for s in specs))
    if len({p[0] for p in key}) != len(key):
        raise ValueError('同一个 SKU 中的规格名不能重复')
    return key


def pairs(a='', b='', c='', d=''):
    group = [Spec(name=a, value=b)]
    if c or d:
        group.append(Spec(name=c, value=d))
    signature(group)
    return group


def label(specs):
    return ' / '.join(f'{s.name} · {s.value}' for s in specs)


class Mapping(BaseModel):
    model_config = ConfigDict(extra='forbid')
    specs: list[Spec] = Field(min_length=1, max_length=2)
    card_id: StrictInt = Field(gt=0, le=9223372036854775807)
    threshold: StrictInt = Field(default=3, ge=0, le=999999)
    trigger: Literal['auto','after_receipt','manual_only','external_only'] = 'auto'


class Config(BaseModel):
    model_config = ConfigDict(extra='forbid')
    active: StrictBool
    version: StrictInt = Field(ge=0, le=2**60)
    rows: list[Mapping] = Field(max_length=MAX_SKU_COMBINATIONS)

    @model_validator(mode='after')
    def distinct(self):
        if self.active and not self.rows:
            raise ValueError('开启严格匹配前请至少绑定一个 SKU')
        keys = {signature(row.specs) for row in self.rows}
        if len(keys) != len(self.rows):
            raise ValueError('同一个 SKU 只能绑定一次')
        return self


class Simulation(BaseModel):
    config: Config
    specs: list[Spec] = Field(max_length=2)
    trigger: Literal['auto','manual','external'] = 'auto'


def parse_object(value):
    if isinstance(value, str):
        try:
            value = json.loads(value)
        except (ValueError, RecursionError):
            return {}
    return value if isinstance(value, dict) else {}


def extract_priced(value):
    """Only accept structured, concrete combinations. Do not infer a Cartesian product."""
    data = parse_object(value)
    config = parse_object(data.get('sku_config') or data.get('skuConfig'))
    if config and config.get('enabled') is not False:
        names = config.get('properties')
        items = config.get('items')
        if isinstance(names,list) and isinstance(items,list) and 1 <= len(names) <= 2:
            for item in items[:MAX_SKU_COMBINATIONS]:
                values = item.get('values') if isinstance(item,dict) else None
                if isinstance(values,list) and len(values) == len(names):
                    try:
                        specs = [Spec(name=p.get('name'),value=v) for p,v in zip(names,values)]
                        yield specs, _price(item.get('price'))
                    except (AttributeError, ValueError):
                        continue
    for field in ('itemSkuList','skuList','skuItems'):
        items = data.get(field)
        if not isinstance(items,list):
            continue
        for item in items[:MAX_SKU_COMBINATIONS]:
            if not isinstance(item,dict):
                continue
            props = item.get('propertyList') or item.get('properties')
            if isinstance(props,list) and 1 <= len(props) <= 2:
                try:
                    specs = [Spec(name=p.get('propertyText') or p.get('name'),
                                  value=p.get('valueText') or p.get('value')) for p in props]
                    yield specs, _price(item.get('priceInCent'), cents=True)
                except (AttributeError, ValueError):
                    continue


def extract(value):
    for specs, _ in extract_priced(value):
        yield specs


def collect_payload(payload, item, *, trusted=False, priced=False):
    """Read known item containers only, never recommendations from other products."""
    result = {}
    data = parse_object(payload)
    for node in [data,parse_object(data.get('data'))]:
        def item_id(obj):
            return obj.get('itemId') or obj.get('item_id') or obj.get('id')

        containers = [parse_object(node.get(k)) for k in ('item','itemDO','itemInfo','itemDetail','detailParams','detail_params')]
        # A detail response may keep the product identifier and SKU list in sibling objects.
        ids = {str(item_id(obj)) for obj in [node,*containers] if item_id(obj)}
        if ids and ids != {str(item)}:
            continue
        if not ids and not trusted:
            continue
        for obj in [node,*containers,parse_object(node.get('skuInfo'))]:
            if item_id(obj) and str(item_id(obj)) != str(item):
                continue
            for specs, amount in extract_priced(obj):
                try:
                    key = signature(specs)
                    group, amounts = result.setdefault(key, ([s.model_dump() for s in specs], set()))
                    if amount is not None:
                        amounts.add(amount)
                except ValueError:
                    continue
    rows = list(result.values())[:MAX_SKU_COMBINATIONS]
    if priced:
        return [(group, next(iter(amounts)) if len(amounts)==1 else None) for group, amounts in rows]
    return [group for group, _ in rows]


def remember(db, account, item, rows, *, priced=False):
    if not rows:
        return
    # A single write keeps prices in the same order as their exact combinations.
    groups, prices = zip(*rows) if priced else (rows, [])
    with db.lock, db.conn:
        db.conn.execute('''INSERT OR REPLACE INTO sku_catalog(owner,account,item,specs,prices)
            SELECT user_id,id,?,?,? FROM cookies WHERE id=? AND user_id IS NOT NULL''',
            (item, json.dumps(groups,ensure_ascii=False), json.dumps(prices), account))


async def capture_response(response, item, *, priced=False):
    """Inspect only same-platform detail responses already requested by normal sync."""
    try:
        url = urlsplit(response.url)
        host = url.hostname or ''
        if not any(host == h or host.endswith('.'+h) for h in ('goofish.com','taobao.com')):
            return []
        if 'detail' not in url.path.lower() or response.status != 200:
            return []
        if int(response.headers.get('content-length',0)) > 3000000:
            return []
        content = await response.text()
        if len(content)>3000000:
            return []
        return collect_payload(content,item,priced=priced)
    except Exception:
        return []


def discover(db, scope, detail):
    owner, account, item = scope
    found = {}

    def add(rows, source):
        for row in rows:
            try:
                specs = [Spec.model_validate(p) for p in row]
                found.setdefault(signature(specs),dict(specs=row,source=source))
            except (TypeError, ValueError):
                continue

    saved = db.conn.execute('SELECT specs FROM sku_catalog WHERE owner=? AND account=? AND item=?',scope).fetchone()
    if saved:
        add(json.loads(saved[0]), '商品同步')
    add(collect_payload(detail,item,trusted=True),'商品资料')
    if db.access.allows(owner,'publish'):
        material = db.conn.execute('''SELECT m.sku_config FROM publish_logs l JOIN product_materials m
            ON m.id=l.material_id AND m.user_id=l.user_id WHERE l.user_id=? AND l.account_id=?
            AND l.item_id=? AND l.status='success' ORDER BY l.id DESC LIMIT 1''',scope).fetchone()
        if material:
            add(collect_payload({'sku_config':material[0]},item,trusted=True),'发布素材')
    if db.access.allows(owner,'orders'):
        recent = db.conn.execute('''SELECT DISTINCT spec_name,spec_value,spec_name_2,spec_value_2
            FROM orders WHERE cookie_id=? AND item_id=? AND spec_name<>'' AND spec_value<>''
            LIMIT ?''',(account,item,MAX_SKU_COMBINATIONS))
        for group in recent:
            try:
                add([[s.model_dump() for s in pairs(*group)]],'历史订单')
            except ValueError:
                continue
    return list(found.values())[:MAX_SKU_COMBINATIONS]


def load(db, scope):
    result = db.conn.execute('''SELECT config FROM sku_delivery WHERE owner=? AND account=? AND item=?''',scope).fetchone()
    return Config.model_validate_json(result[0]) if result else Config(active=False,version=0,rows=[])


def active(db, scope):
    with db.lock:
        row = db.conn.execute('''SELECT s.owner,c.user_id FROM sku_delivery s
            LEFT JOIN cookies c ON c.id=s.account WHERE s.account=? AND s.item=? AND s.active=1''',scope[1:]).fetchone()
        if row and (row[0] != scope[0] or row[0] != row[1]):
            raise ValueError('SKU 配置所属用户与发货账号不一致')
        return bool(row)


def require_item(db,scope):
    row = db.conn.execute('''SELECT i.item_title,i.item_detail FROM item_info i JOIN cookies c ON c.id=i.cookie_id
        WHERE c.user_id=? AND i.cookie_id=? AND i.item_id=?''',scope).fetchone()
    if not row:
        raise ValueError('商品不存在或无权访问，请重新同步商品')
    return row


def card_list(db, owner, card_id=None, *, available=True):
    sql = '''SELECT id,name,type,enabled,spec_name,spec_value,spec_name_2,spec_value_2,is_multi_spec,
        CASE WHEN type='data' THEN data_content END FROM cards WHERE user_id=?'''
    params = [owner]
    if card_id is not None:
        sql += ' AND id=?'
        params.append(card_id)
    cards = {}
    for cid,name,kind,enabled,n,v,n2,v2,multi,data in db.conn.execute(sql,params):
        compatible = True
        specs = []
        if multi:
            try:
                specs = [p.model_dump() for p in pairs(n,v,n2,v2)]
            except ValueError:
                compatible = False
        stock = sum(bool(s.strip()) for s in (data or '').split('\n')) if kind=='data' else None
        if available and stock:
            from utils.receipt_delivery import held_units
            stock = max(0,stock - held_units(db, cid))
        cards[cid] = dict(id=cid,name=name,type=kind,enabled=bool(enabled),specs=specs,valid=compatible,stock=stock)
    return cards


def problem(row,card):
    if not card:
        return '卡券不存在或无权访问'
    if not card['enabled']:
        return '卡券已停用'
    if not card['valid'] or (card['specs'] and signature([Spec(**s) for s in card['specs']]) != signature(row.specs)):
        return '卡券规格与 SKU 不一致'
    return ''


def save(db,scope,config):
    with db.lock, db.conn:
        db.conn.execute('BEGIN IMMEDIATE')
        require_item(db,scope)
        if load(db,scope).version != config.version:
            raise ValueError('配置已被更新，请重新打开后再保存')
        cards = card_list(db,scope[0])
        for row in config.rows:
            reason = problem(row,cards.get(row.card_id))
            if reason:
                raise ValueError(f'{label(row.specs)} · {reason}')
        updated = config.model_copy(update={'version':config.version+1})
        db.conn.execute('INSERT OR REPLACE INTO sku_delivery VALUES (?,?,?,?,?,?)',
                        (*scope,updated.version,updated.active,updated.model_dump_json()))
        if updated.active:
            db.conn.execute('UPDATE item_info SET is_multi_spec=1 WHERE cookie_id=? AND item_id=?',scope[1:])
        else:
            db.conn.execute('DELETE FROM sku_alerts WHERE owner=? AND account=? AND item=?',scope)
        return updated


def match(config, specs):
    if not config.active:
        return None,'当前未启用严格匹配，将使用原发货规则'
    try:
        key = signature(specs)
    except ValueError:
        return None,'订单规格缺失或不完整'
    for row in config.rows:
        if signature(row.specs)==key:
            return row,''
    return None,'没有完全匹配的 SKU'


def resolve(db, owner, config, specs):
    row, reason = match(config,specs)
    if not row:
        return None,None,reason
    card = card_list(db,owner,row.card_id).get(row.card_id)
    return row,card,problem(row,card)


def simulate(db, scope, trial):
    with db.lock:
        require_item(db,scope)
        row,card,reason = resolve(db,scope[0],trial.config,trial.specs)
        if reason:
            return dict(ok=False,reason=reason)
        permission = evaluate_rule_trigger_access(row.trigger,trial.trigger)
        if not permission['allowed']:
            return dict(ok=False,reason=permission['reason'])
        if card['stock']==0:
            return dict(ok=False,reason='对应批量卡券已无可用库存')
        reason = '付款后仅标记无需物流，交易完成后发券' if row.trigger == 'after_receipt' else '精确匹配'
        return dict(ok=True,card=card,reason=reason,trigger=row.trigger)


def build_rule(db,scope,specs):
    """Convert an exact binding to the existing delivery pipeline without inventing a rule ID."""
    with db.lock:
        require_item(db,scope)
        config = load(db,scope)
        row,_,reason = resolve(db,scope[0],config,specs)
        if reason:
            return None,reason
        card = db.get_card_by_id(row.card_id,scope[0])
        if not card or not card['enabled']:
            return None,'卡券已删除或停用'
        second = row.specs[1] if len(row.specs)==2 else None
        return dict(id=None,keyword='SKU · '+label(row.specs),card_id=card['id'],card_name=card['name'],
                    card_type=card['type'],card_description=card['description'],card_delay_seconds=card['delay_seconds'],
                    trigger_mode=row.trigger,sku_version=config.version,delivery_count=1,is_multi_spec=True,
                    spec_name=row.specs[0].name,spec_value=row.specs[0].value,
                    spec_name_2=second.name if second else '',spec_value_2=second.value if second else '',
                    **{k:card[k] for k in ('api_config','text_content','data_content','image_url')}),''


def list_items(db,owner):
    with db.lock:
        items = db.conn.execute('''SELECT i.cookie_id,i.item_id,i.item_title,i.is_listed,COALESCE(s.active,0),
            (SELECT COUNT(*) FROM sku_alerts a WHERE a.owner=c.user_id AND a.account=i.cookie_id AND a.item=i.item_id)
            FROM item_info i JOIN cookies c ON c.id=i.cookie_id LEFT JOIN sku_delivery s ON s.owner=c.user_id
            AND s.account=i.cookie_id AND s.item=i.item_id WHERE c.user_id=?
            ORDER BY 6 DESC,5 DESC,i.is_listed DESC,i.updated_at DESC,i.id DESC''',(owner,)).fetchall()
        return [dict(account=a,item=i,title=t or i,listed=bool(l),active=bool(s),alerts=n)
                for a,i,t,l,s,n in items]


def editor(db,scope):
    with db.lock:
        title, detail = require_item(db,scope)
        alerts = db.conn.execute('''SELECT kind,message,created,sent FROM sku_alerts
            WHERE owner=? AND account=? AND item=? ORDER BY created DESC LIMIT 20''',scope)
        return dict(title=title or scope[2],config=load(db,scope).model_dump(),
                    cards=list(card_list(db,scope[0]).values()),suggestions=discover(db,scope,detail),
                    alerts=[dict(kind=k,message=m,created=t,sent=bool(s)) for k,m,t,s in alerts],
                    notifications=bool(db.access.allows(scope[0],'notifications') and
                                       any(n.get('enabled',True) for n in db.get_account_notifications(scope[1]))))


def block(db,scope,order,reason):
    """Queue a single notification per order and failure. Never add card data to it."""
    with db.lock, db.conn:
        if active(db,scope):
            db.conn.execute('''INSERT OR IGNORE INTO sku_alerts(owner,account,item,kind,identity,message,created)
                VALUES (?,?,?,'blocked',?,?,?)''',
                (*scope,str(order or '-')+'|'+reason,f'订单 {order or "未识别"} 已拦截 · {reason}',int(time.time())))


def check_stock(db):
    """A new alert is armed after replenishment. Empty stock escalates an existing low alert."""
    with db.lock:
        scopes = db.conn.execute('''SELECT s.owner,s.account,s.item,s.config FROM sku_delivery s
            JOIN cookies c ON c.id=s.account AND c.user_id=s.owner
            JOIN item_info i ON i.cookie_id=s.account AND i.item_id=s.item AND i.is_listed=1
            WHERE s.active=1 ORDER BY s.owner''').fetchall()
    owner_cached = None
    for owner,account,item,raw in scopes:
        scope = owner,account,item
        try:
            with db.lock, db.conn:
                current_config = db.conn.execute(
                    'SELECT config FROM sku_delivery WHERE owner=? AND account=? AND item=? AND active=1',scope).fetchone()
                if not current_config or current_config[0]!=raw or not db.access.allows(owner,'delivery','cards','items'):
                    continue
                if owner_cached!=owner:
                    cards=card_list(db,owner)
                    owner_cached=owner
                previous = {r[0] for r in db.conn.execute(
                    "SELECT identity FROM sku_alerts WHERE owner=? AND account=? AND item=? AND kind='stock'",scope)}
                current=set()
                for row in Config.model_validate_json(raw).rows:
                    card = cards.get(row.card_id)
                    reason = problem(row,card)
                    if not reason:
                        stock=card['stock']
                        if stock is None or stock>row.threshold:
                            continue
                        reason='库存耗尽' if not stock else '低库存'
                    identity=json.dumps([signature(row.specs),row.card_id,row.threshold,reason],ensure_ascii=False)
                    current.add(identity)
                    text=f'{label(row.specs)} · {reason}'
                    if card and card['stock'] is not None:
                        text+=f" · 可用 {card['stock']} 份，预警线 {row.threshold} 份"
                    if identity not in previous:
                        db.conn.execute('''INSERT OR IGNORE INTO sku_alerts(owner,account,item,kind,identity,message,created)
                            VALUES (?,?,?,'stock',?,?,?)''',(*scope,identity,text,int(time.time())))
                    else:
                        db.conn.execute('''UPDATE sku_alerts SET message=? WHERE owner=? AND account=? AND item=?
                            AND kind='stock' AND identity=? AND message<>?''',(text,*scope,identity,text))
                for identity in previous-current:
                    db.conn.execute("DELETE FROM sku_alerts WHERE owner=? AND account=? AND item=? AND kind='stock' AND identity=?",
                                    (*scope,identity))
        except Exception:
            logger.warning('跳过异常 SKU 库存配置')
    with db.lock,db.conn:
        db.conn.execute("DELETE FROM sku_alerts WHERE kind='blocked' AND created<?",(int(time.time())-7*86400,))


async def send_pending(db):
    now=int(time.time())
    with db.lock:
        alerts=db.conn.execute('''SELECT a.rowid,a.owner,a.account,a.item,a.kind,a.message,a.created
            FROM sku_alerts a JOIN cookies c ON c.id=a.account AND c.user_id=a.owner
            JOIN sku_delivery s ON (s.owner,s.account,s.item)=(a.owner,a.account,a.item) AND s.active=1
            JOIN item_info i ON i.cookie_id=a.account AND i.item_id=a.item
            WHERE a.sent=0 AND a.retry<=? AND (a.kind='blocked' OR i.is_listed=1)
            ORDER BY a.retry,a.created LIMIT 50''',(now,)).fetchall()
    for rid,owner,account,item,kind,message,created in alerts:
        with db.lock,db.conn:
            if not db.conn.execute('''UPDATE sku_alerts SET retry=? WHERE rowid=? AND owner=? AND account=?
                AND item=? AND message=? AND created=? AND sent=0 AND retry<=?''',
                (now+900,rid,owner,account,item,message,created,now)).rowcount:
                continue
            if not db.access.allows(owner,'delivery','cards','items','notifications') or not any(
                    channel.get('enabled',True) for channel in db.get_account_notifications(account)):
                continue
        title='SKU 库存预警' if kind=='stock' else 'SKU 发货拦截'
        try:
            ok=await asyncio.wait_for(dispatch_account_notifications(
                account,f'{title}\n商品 ID {item}\n{message}',title=title,notification_type='delivery',
                template_context={'item_id':item,'result':message}),timeout=20)
            if ok:
                with db.lock,db.conn:
                    db.conn.execute('''UPDATE sku_alerts SET sent=1 WHERE rowid=? AND owner=? AND account=?
                        AND item=? AND created=? AND retry=?''',(rid,owner,account,item,created,now+900))
        except Exception:
            logger.warning('SKU 通知发送未完成，将稍后重试')


async def monitor(db):
    while True:
        try:
            await asyncio.to_thread(check_stock,db)
            await send_pending(db)
        except Exception:
            logger.warning('SKU 预警检查暂时不可用，将在下一周期重试')
        await asyncio.sleep(60)


def check_relist_stock(db, scope, card_id, minimum):
    """Strict products have no implicit fallback card. Check all actual bindings."""
    if not active(db,scope):
        return False
    config = load(db,scope)
    if not config.active or card_id not in {row.card_id for row in config.rows}:
        raise ValueError('请为续售选择已绑定到原商品 SKU 的卡券')
    cards = card_list(db,scope[0])
    for row in config.rows:
        card = cards.get(row.card_id)
        reason = problem(row,card)
        if reason:
            raise ValueError('SKU 发货配置不可用，请核对绑定卡券')
        if card['stock'] is not None and card['stock'] < minimum:
            raise ValueError('商品有 SKU 卡密库存不足，等待补充库存')
    return True


def relist(conn,owner,account,old,new):
    """Runs inside the relist transaction. Never overwrite a destination mapping."""
    source = conn.execute("""SELECT version,config FROM sku_delivery
        WHERE owner=? AND account=? AND item=? AND active=1""",(owner,account,old)).fetchone()
    target = conn.execute("""SELECT active,config FROM sku_delivery
        WHERE owner=? AND account=? AND item=?""",(owner,account,new)).fetchone()
    if target and (source or target[0]):
        if not source or not target[0] or Config.model_validate_json(source[1]).rows != Config.model_validate_json(target[1]).rows:
            raise ValueError('新商品已有不同的 SKU 发货配置，请人工核对')
    if not source:
        return False
    if not target:
        conn.execute("INSERT INTO sku_delivery(owner,account,item,version,active,config) VALUES (?,?,?,?,1,?)",
                     (owner,account,new,*source))
    conn.execute('UPDATE item_info SET is_multi_spec=1 WHERE cookie_id=? AND item_id=?',(account,new))
    conn.execute("DELETE FROM sku_alerts WHERE owner=? AND account=? AND item=? AND kind='stock'",(owner,account,old))
    return True
