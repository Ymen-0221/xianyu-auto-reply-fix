"""Two stages for explicitly configured no-logistics orders. No card content in the queue."""
import asyncio
import json
import time

from loguru import logger

from utils import order_shipping, sku_delivery
from utils.delivery_spec import find_matching_spec_entry, split_bound_item_ids

MODE = 'after_receipt'
LABELS = {
    'checking': '待核实付款，尚未标记发货',
    'confirming': '核对无需物流发货结果',
    'waiting': '已标发货，待确认收货',
    'delay': '交易完成，等待发券',
    'refunding': '退款或售后中，暂停发券',
    'sending': '正在发券',
    'review': '发券结果待人工核查',
    'blocked': '规则或库存异常，待核查',
    'cancelled': '交易关闭，已停止发券',
    'done': '收货后已发券',
}


def initialize(cursor):
    cursor.execute("""CREATE TABLE IF NOT EXISTS receipt_deliveries (
        order_id TEXT PRIMARY KEY, owner INTEGER NOT NULL, account TEXT NOT NULL,
        item TEXT NOT NULL, buyer TEXT NOT NULL, rule_id INTEGER, card_id INTEGER NOT NULL,
        kind TEXT NOT NULL, specs TEXT NOT NULL, units INTEGER NOT NULL, sent INTEGER NOT NULL DEFAULT 0,
        delay INTEGER NOT NULL, state TEXT NOT NULL, next_check INTEGER NOT NULL DEFAULT 0,
        attempts INTEGER NOT NULL DEFAULT 0, updated INTEGER NOT NULL, created INTEGER NOT NULL)""")
    cursor.execute("CREATE INDEX IF NOT EXISTS receipt_due ON receipt_deliveries(owner,account,state,next_check)")
    cursor.execute("CREATE INDEX IF NOT EXISTS receipt_stock ON receipt_deliveries(card_id,state)")
    cursor.execute("""CREATE TRIGGER IF NOT EXISTS receipt_order_removed AFTER DELETE ON orders
        BEGIN DELETE FROM receipt_deliveries WHERE order_id=OLD.order_id; END""")
    cursor.execute("""CREATE TRIGGER IF NOT EXISTS receipt_account_removed AFTER DELETE ON cookies
        BEGIN DELETE FROM receipt_deliveries WHERE account=OLD.id; END""")
    cursor.execute("""CREATE TRIGGER IF NOT EXISTS receipt_owner_changed AFTER UPDATE OF user_id ON cookies
        WHEN OLD.user_id IS NOT NEW.user_id
        BEGIN DELETE FROM receipt_deliveries WHERE account=OLD.id; END""")
    # A completion notification only wakes the checker. It never authorizes sending.
    cursor.execute("""CREATE TRIGGER IF NOT EXISTS receipt_status_changed AFTER UPDATE OF order_status ON orders
        WHEN NEW.order_status IS NOT OLD.order_status AND NEW.order_status IN ('completed','cancelled','refunding','shipped')
        BEGIN UPDATE receipt_deliveries SET next_check=0 WHERE order_id=NEW.order_id
            AND account=NEW.cookie_id AND (state IN ('checking','waiting','confirming','blocked','refunding')
                 OR (state='delay' AND NEW.order_status IN ('refunding','cancelled'))); END""")


def held_units(db, card_id, exclude=''):
    return db.conn.execute("""SELECT COALESCE(SUM(units-sent),0) FROM receipt_deliveries
        WHERE card_id=? AND order_id<>? AND kind='data'
        AND state IN ('checking','confirming','waiting','refunding','delay','sending','blocked')""", (card_id, exclude or '')).fetchone()[0]


def get(db, oid):
    if not oid:
        return None
    with db.lock:
        cur = db.conn.execute('SELECT * FROM receipt_deliveries WHERE order_id=?', (oid,))
        row = cur.fetchone()
        return dict(zip((c[0] for c in cur.description), row)) if row else None


def statuses(db, owner, account, oid=None):
    with db.lock:
        rows = db.conn.execute("""SELECT d.order_id,d.state,d.sent,d.units,o.order_status
            FROM receipt_deliveries d JOIN orders o ON o.order_id=d.order_id AND o.cookie_id=d.account
            JOIN cookies c ON c.id=d.account AND c.user_id=d.owner WHERE d.owner=? AND d.account=?
            AND (? IS NULL OR d.order_id=?)""", (owner, account, oid, oid))
        return {oid: ('退款中，暂停发券' if status == 'refunding' and state not in ('done','review','cancelled')
                      else LABELS.get(state, '待核查')) + f' · {sent}/{units}'
                for oid, state, sent, units, status in rows}


def move(db, job, state, wait=0, *, sent=None, attempts=None):
    """Only the task which owns the previous phase can advance it."""
    changed = job['state'] != state or sent is not None
    now = int(time.time())
    with db.lock, db.conn:
        updated = db.conn.execute("""UPDATE receipt_deliveries
            SET state=?,next_check=?,updated=?,sent=COALESCE(?,sent),attempts=COALESCE(?,attempts)
            WHERE order_id=? AND owner=? AND account=? AND state=? AND sent=?""",
            (state, now + wait, now, sent, attempts, job['order_id'], job['owner'],
             job['account'], job['state'], job['sent']))
        if not updated.rowcount:
            return False
        job.update(state=state, next_check=now+wait, updated=now)
        if sent is not None:
            job['sent'] = sent
        if attempts is not None:
            job['attempts'] = attempts
    if changed:
        try:
            from order_event_hub import publish_order_update_event
            publish_order_update_event(job['order_id'],source='receipt_delivery')
        except Exception:
            logger.warning('发券进度已保存，实时推送暂不可用')
    return True


def log(live, job, status, reason):
    live._record_delivery_log(order_id=job['order_id'], item_id=job['item'], buyer_id=job['buyer'],
                              status=status, reason=reason, channel='auto',
                              rule_meta=dict(rule_id=job['rule_id'], card_type=job['kind'], match_mode=MODE))


def specs(order):
    return json.dumps(sorted((str(order.get(n) or '').strip(), str(order.get(v) or '').strip())
                             for n, v in [('spec_name','spec_value'), ('spec_name_2','spec_value_2')]))


def same_order(order, job):
    return bool(order and all(str(order.get(field) or '') == str(job[key]) for field,key in (
        ('cookie_id','account'), ('order_id','order_id'), ('buyer_id','buyer'), ('item_id','item')))
        and specs(order) == job['specs'])


def permitted(db, live, job):
    if live.cookie_id != job['account'] or live.user_id != job['owner'] or job['buyer'] == str(live.myid):
        return False
    with db.lock:
        active = db.conn.execute("""SELECT 1 FROM cookies c LEFT JOIN cookie_status s ON s.cookie_id=c.id
            WHERE c.id=? AND c.user_id=? AND c.auto_confirm=1 AND COALESCE(s.enabled,1)=1""",
            (job['account'], job['owner'])).fetchone()
    return bool(active and live.is_auto_confirm_enabled() and
                not live._check_buyer_blacklist_for_action(buyer_id=job['buyer'], item_id=job['item'],
                    order_id=job['order_id'], action='收货后发券', channel='auto'))


def current_binding(db, job, order):
    scope = (job['owner'], job['account'], job['item'])
    if sku_delivery.active(db, scope):
        if job['rule_id'] is not None:
            return False
        pairs = sku_delivery.pairs(*(order.get(k) or '' for k in ('spec_name','spec_value','spec_name_2','spec_value_2')))
        rule, _ = sku_delivery.build_rule(db, scope, pairs)
    else:
        rule = db.get_delivery_rule_by_id(job['rule_id'],job['owner']) if job['rule_id'] else None
        if not rule:
            return False
        bound = split_bound_item_ids(rule.get('item_id'))
        if bound and job['item'] not in bound and not rule.get('keyword'):
            return False
        # 付款后规则仍可编辑，发券前按原订单再次核对当前生效的规格。
        entries = rule.get('spec_rules')
        if entries and not find_matching_spec_entry(
            entries, spec_name=order.get('spec_name'), spec_value=order.get('spec_value'),
            spec_name_2=order.get('spec_name_2'), spec_value_2=order.get('spec_value_2'),
            target_item_id=job['item'], bound_item_ids=bound or [job['item']],
        ):
            return False
    return bool(rule and rule.get('enabled',True) and rule['card_id'] == job['card_id']
                and rule['card_type'] == job['kind'] and rule['trigger_mode'] == MODE)


def stock_ok(db, job):
    with db.lock:
        card = sku_delivery.card_list(db,job['owner'],job['card_id'],available=False).get(job['card_id'])
        return bool(card and card['enabled'] and card['type'] == job['kind'] and
                    (card['stock'] is None or card['stock'] - held_units(db,job['card_id'],job['order_id'])
                     >= job['units'] - job['sent']))


async def platform_status(live, job):
    # Never use a buyer's message, a cached order or a keyword in the page body as proof.
    detail = await live.fetch_order_detail_info(job['order_id'], force_refresh=True, receipt_only=True)
    if not detail:
        return 'unavailable'
    if detail.get('from_cache') or str(detail.get('order_id')) != job['order_id']:
        return None
    if detail.get('order_status_source') != 'structured_response':
        return None
    if any(str(detail[k]) != job[v] for k,v in (('item_id','item'), ('buyer_id','buyer'),('cookie_id','account'))
           if detail.get(k)):
        return None
    if detail.get('spec_value') and specs(detail) != job['specs']:
        return None
    if detail.get('quantity') and str(detail['quantity']) != str(job['units']):
        if job['units'] > 1 or job.get('multi'):
            return None
    return detail.get('order_status')


def set_order(db, job, status):
    # Never move a refund, closure or completed transaction back to shipped.
    with db.lock, db.conn:
        db.conn.execute("""UPDATE orders SET order_status=?,updated_at=CURRENT_TIMESTAMP
            WHERE order_id=? AND cookie_id=? AND item_id=? AND buyer_id=?
            AND order_status IN ('pending_ship','shipped') AND order_status<>?
            AND EXISTS(SELECT 1 FROM cookies WHERE id=orders.cookie_id AND user_id=?)""",
            (status,job['order_id'],job['account'],job['item'],job['buyer'],status,job['owner']))


async def mark_shipped(db, live, job):
    if not move(db,job,'confirming',120,attempts=job['attempts']+1):
        return False
    try:
        async with order_shipping.sending(live,job['order_id']):
            order = db.get_order_by_id(job['order_id'])
            if (not same_order(order,job) or order['order_status'] != 'pending_ship'
                    or not permitted(db,live,job) or not current_binding(db,job,order)
                    or not stock_ok(db,job) or db.get_delivery_finalization_states(job['order_id'])):
                stop_for_review(db,live,job,'执行无需物流发货前订单、库存或权限已变更，请核查')
                raise RuntimeError('order changed')
            response = await live.auto_confirm(job['order_id'],job['item'])
            if not response or not response.get('success'):
                raise RuntimeError('unconfirmed')
    except Exception:
        # An ambiguous result is reconciled against the platform before any retry.
        return False
    set_order(db,job,'shipped')
    current = db.get_order_by_id(job['order_id'])
    wait = 300 if current and current.get('order_status')=='shipped' else 0
    return move(db,job,'waiting',wait)


async def start(db, live, rule, oid, item, buyer, expected):
    """Payment only dispatches the platform action. No provider call, card readout or chat message."""
    order = db.get_order_by_id(oid) if oid else None
    if not order or not item or not buyer or order.get('order_status') not in ('processing','pending_ship'):
        return 'skipped', '仅接受已付款、待发货的卖家订单'
    units = 1
    multi = db.get_item_multi_quantity_delivery_status(live.cookie_id,item)
    if multi:
        units = max(1,int(order.get('quantity') or expected or 1))
    job = dict(order_id=str(oid),owner=live.user_id,account=live.cookie_id,item=str(item),buyer=str(buyer),
               card_id=rule['card_id'],rule_id=rule['id'],kind=rule['card_type'],specs=specs(order),
               units=units,sent=0,delay=max(0,int(rule.get('card_delay_seconds') or 0)),
               attempts=0,state='confirming',multi=multi)
    if not same_order(order,job) or not permitted(db,live,job):
        return 'skipped','订单归属、买家或自动发货权限不符合条件'
    if job['kind']=='yifan_api' and sku_delivery.parse_object(rule.get('api_config')).get('require_account'):
        return 'failed','需要买家填写充值账号的卡券不支持收货后发券'
    status = await platform_status(live,job)
    if status == 'unavailable' and order['order_status']=='pending_ship':
        job['state'] = 'checking'
    elif status != 'pending_ship':
        return 'skipped','平台状态或订单信息不匹配，未标记发货'
    now = int(time.time())
    with db.lock,db.conn:
        if status=='pending_ship':
            # A concurrent payment notification may arrive before the local state transition.
            db.conn.execute("""UPDATE orders SET order_status='pending_ship',updated_at=CURRENT_TIMESTAMP
                WHERE order_id=? AND cookie_id=? AND item_id=? AND buyer_id=? AND order_status='processing'
                AND shipping_closed=0""", (oid,job['account'],job['item'],job['buyer']))
        order = db.get_order_by_id(oid)
        if (not same_order(order,job) or order['order_status']!='pending_ship'
                or not current_binding(db,job,order) or db.get_delivery_finalization_states(oid)):
            return 'skipped','订单或规则已改变，请核查'
        # Do not reuse a legacy send that failed between reserving stock and recording its outcome.
        prior = db.conn.execute("SELECT 1 FROM data_card_reservations WHERE order_id=? "
                                "AND status IN ('reserved','sent','consumed') LIMIT 1", (oid,)).fetchone()
        if prior:
            return 'failed','已有卡密预占或发送记录，请核对后处理，未标记发货'
        if not stock_ok(db,job):
            return 'failed','卡券已停用或可用库存不足，未标记发货'
        added = db.conn.execute("""INSERT OR IGNORE INTO receipt_deliveries
            (order_id,owner,account,item,buyer,rule_id,card_id,kind,specs,units,delay,state,next_check,updated,created)
            VALUES (:order_id,:owner,:account,:item,:buyer,:rule_id,:card_id,:kind,:specs,:units,:delay,
                    :state,:check_at,:now,:now)""",dict(job,check_at=now+120,now=now))
        if not added.rowcount:
            return 'skipped','该订单已进入收货后发券流程'
    if job['state']=='checking':
        return 'pending','暂未取得有效的卖家订单状态，稍后自动复核，尚未标记发货'
    if await mark_shipped(db,live,job):
        return 'pending','无需物流已发货，等待确认收货，尚未发送卡券'
    if job['state']=='review':
        return 'failed','执行无需物流发货前订单、库存或权限已变更，请核查'
    return 'pending','平台发货结果待核实，未发送卡券'


def allowed_release(db, live, job, rule):
    stored = get(db,job['order_id'])
    order = db.get_order_by_id(job['order_id'])
    return (stored and stored['state']=='sending' and stored['sent']==job['sent']
            and same_order(order,job) and order['order_status']=='completed'
            and permitted(db,live,job) and current_binding(db,job,order)
            and not (job['kind']=='yifan_api' and sku_delivery.parse_object(rule.get('api_config')).get('require_account'))
            and rule.get('trigger_mode')==MODE and rule.get('id')==job['rule_id']
            and rule.get('card_id')==job['card_id'] and rule.get('card_type')==job['kind'])


def stop_for_review(db, live, job, reason):
    if move(db,job,'review'):
        log(live,job,'unknown',reason)


async def issue(db, live, job):
    oid, item, buyer = job['order_id'],job['item'],job['buyer']
    if not move(db,job,'sending'):
        return
    try:
        while job['sent'] < job['units']:
            unit = job['sent']+1
            order = db.get_order_by_id(oid)
            if (not same_order(order,job) or order['order_status']!='completed'
                    or db.get_delivery_finalization_state(oid,unit)):
                return stop_for_review(db,live,job,'订单或发券记录已变化，请核对')
            chat = str(order.get('sid') or '').split('@')[0]
            meta = await live._auto_delivery(item, '待获取商品信息', oid, buyer, chat, include_meta=True,
                delivery_unit_index=unit,expected_quantity=job['units'],receipt_job=job)
            if not meta or not meta.get('success') or not meta.get('delivery_steps'):
                return stop_for_review(db,live,job,'交易完成后未能准备卡券，请核对绑定、库存及服务商结果')
            if not allowed_release(db,live,job,dict(meta,id=meta.get('rule_id'))):
                live._release_data_reservation_if_needed(meta,error='发送前订单状态或配置已变化')
                return stop_for_review(db,live,job,'发送前订单状态或配置已变化，已停止发券')
            steps = live._apply_delivery_unit_numbering(meta['delivery_steps'],unit,job['units'],job['kind'])
            if chat and live.ws:
                await live._send_delivery_steps(live.ws,chat,buyer,steps,card_id=job['card_id'],log_prefix='收货后发券')
            else:
                await live.send_delivery_steps_once(buyer,item,steps)
            # If the process dies during send, leave the job for review. Never replay an ambiguous send.
            if not live._mark_data_reservation_sent_if_needed(meta):
                raise RuntimeError('reservation')
            result = await live._finalize_delivery_after_send(meta,oid,item,skip_confirm=True)
            compact = {k:meta.get(k) for k in ('delivery_unit_index','rule_id','card_id','card_type','trigger_mode')}
            if not result.get('success') or not live._persist_delivery_finalization_state(
                    oid,item,buyer,compact,status='finalized'):
                raise RuntimeError('finalization')
            if not move(db,job,'done' if unit==job['units'] else 'sending',sent=unit):
                raise RuntimeError('progress')
            log(live,job,'success',f'确认收货后已发送卡券 {unit}/{job["units"]}')
    except (Exception, asyncio.CancelledError) as exc:
        stop_for_review(db,live,job,'发券中断或发送结果不确定，已停止重发，请核对聊天及卡券记录')
        if isinstance(exc,asyncio.CancelledError):
            raise


async def check(db, live, job):
    oid = job['order_id']
    order = db.get_order_by_id(oid)
    if not same_order(order,job):
        return stop_for_review(db,live,job,'订单、商品、买家或规格发生变化')
    if job['attempts']==0 and time.time()-job['created']>3600:
        return stop_for_review(db,live,job,'长时间无法核实付款，未执行无需物流发货，请核对订单')
    if job['state']=='sending':
        return stop_for_review(db,live,job,'发现中断的发券任务，请核实是否已发券')
    if order['order_status']=='cancelled':
        if move(db,job,'cancelled'):
            log(live,job,'skipped','交易已关闭，停止发券')
        return
    if order['order_status']=='refunding':
        # A refund notification takes precedence over a stale completed detail.
        # A final closure releases held stock even when the closing event was lost.
        if permitted(db,live,job) and await platform_status(live,job)=='cancelled':
            if move(db,job,'cancelled'):
                log(live,job,'skipped','平台退款已结束并关闭交易，停止发券')
            return
        return move(db,job,'refunding',300)
    if not permitted(db,live,job):
        return move(db,job,job['state'],120)
    if not current_binding(db,job,order) or not stock_ok(db,job):
        previous = job['state']
        if move(db,job,'blocked',300) and previous!='blocked':
            log(live,job,'pending','原规则、卡券或库存不可用，等待恢复后复核')
        return
    job['multi'] = db.get_item_multi_quantity_delivery_status(job['account'],job['item'])
    status = await platform_status(live,job)
    order = db.get_order_by_id(oid)
    if not same_order(order,job) or order['order_status'] in ('refunding','cancelled') or not permitted(db,live,job):
        return move(db,job,job['state'],60)
    if status=='cancelled':
        set_order(db,job,'cancelled')
        if move(db,job,'cancelled'):
            log(live,job,'skipped','平台已关闭交易，停止发券')
    elif status=='refunding':
        return move(db,job,'refunding',300)
    elif not job['attempts'] and status in ('shipped','completed'):
        return stop_for_review(db,live,job,'本任务尚未执行发货，平台已发货或交易已完成，请人工核对')
    elif status=='pending_ship' and job['state'] in ('checking','confirming','blocked','refunding') and order['order_status']=='pending_ship':
        if job['attempts']>=3:
            return stop_for_review(db,live,job,'多次未能完成无需物流发货，请核查平台订单')
        if await mark_shipped(db,live,job):
            log(live,job,'pending','已补确认无需物流，等待交易完成')
    elif status=='shipped':
        set_order(db,job,'shipped')
        move(db,job,'waiting',900)
    elif status=='completed':
        set_order(db,job,'completed')
        if job['delay'] and job['state']!='delay':
            if move(db,job,'delay',job['delay']):
                log(live,job,'pending','交易完成，等待卡券设置的发货延时')
            return
        await issue(db,live,job)
    else:
        # Inconclusive/unsupported evidence does not authorize either platform action.
        move(db,job,job['state'],120)


async def poll(db, live, limit=4):
    with db.lock:
        due = db.conn.execute("""SELECT order_id FROM receipt_deliveries
            WHERE owner=? AND account=? AND state IN ('checking','confirming','waiting','refunding','blocked','delay','sending')
            AND next_check<=? ORDER BY next_check,created LIMIT ?""",
            (live.user_id,live.cookie_id,int(time.time()),limit)).fetchall()
    for (oid,) in due:
        try:
            async with live._acquire_order_lock(oid):
                job = get(db,oid)
                if (not job or job['owner']!=live.user_id or job['account']!=live.cookie_id
                        or job['state'] in ('cancelled','done','review') or job['next_check']>time.time()):
                    continue
                try:
                    await check(db,live,job)
                except Exception:
                    move(db,job,job['state'],120)
                    logger.warning('收货后发券复核暂未完成，稍后重试')
        except asyncio.TimeoutError:
            continue


async def watch(live, ws):
    from db_manager import db_manager
    while live.ws is ws:
        try:
            await poll(db_manager,live)
        except Exception:
            logger.warning('收货后发券队列暂不可用')
        await asyncio.sleep(8)
