"""AI context is derived from the chat transcript. No generated draft is a sent message."""
import asyncio
from collections import OrderedDict, deque
from datetime import datetime, timedelta, timezone
import json
import re
import time
from urllib.parse import parse_qs, urlsplit

from loguru import logger
from pydantic import BaseModel, Field

from utils.ai_pause import _id, _known


class MemoryOptions(BaseModel):
    enabled: bool = True
    limit: int = Field(default=40, ge=5, le=100)
    merge: bool = True
    delay: int | None = Field(default=None, ge=0, le=30)
    manual: bool = True
    rules: bool = True
    summary: bool = True
    remote: bool = False
    separate_items: bool = True


class TestTurn(BaseModel):
    question: str = Field(min_length=1, max_length=2000)
    answer: str = Field(min_length=1, max_length=4000)


def options(raw=None):
    try:
        if isinstance(raw, str):
            raw = json.loads(raw)
        return MemoryOptions.model_validate(raw or {}).model_dump()
    except ValueError:
        return MemoryOptions(enabled=False).model_dump()


def initialize(cursor):
    for table, columns in (
        ('ai_reply_settings', {'memory_json': "TEXT NOT NULL DEFAULT '{}'"}),
        ('chat_messages', {'ai_visible': 'INTEGER DEFAULT 1', 'platform_id': 'TEXT'}),
    ):
        known = {r[1] for r in cursor.execute(f'PRAGMA table_info({table})')}
        for col, spec in columns.items():
            if col not in known:
                cursor.execute(f'ALTER TABLE {table} ADD COLUMN {col} {spec}')
    cursor.execute('''CREATE INDEX IF NOT EXISTS idx_ai_chat_seq ON chat_messages(cookie_id,chat_id,id)''')
    cursor.execute('''CREATE INDEX IF NOT EXISTS idx_ai_chat_platform
        ON chat_messages(cookie_id,chat_id,platform_id) WHERE platform_id IS NOT NULL''')
    cursor.execute('''CREATE TABLE IF NOT EXISTS ai_memory_reset (
        cookie_id TEXT, chat_id TEXT, last_id INTEGER NOT NULL,
        cleared_at REAL NOT NULL, PRIMARY KEY(cookie_id,chat_id))''')
    # Account identifiers may be reused. Never pass an earlier owner's transcript to a model.
    for name, event in [('removed', 'DELETE'), ('transferred','UPDATE OF user_id')]:
        when = 'WHEN NEW.user_id <> OLD.user_id' if name == 'transferred' else ''
        cursor.execute(f'''CREATE TRIGGER IF NOT EXISTS ai_memory_{name} AFTER {event} ON cookies
            {when} BEGIN
                INSERT OR REPLACE INTO ai_memory_reset(cookie_id,chat_id,last_id,cleared_at)
                VALUES (OLD.id,'',COALESCE((SELECT MAX(id) FROM chat_messages WHERE cookie_id=OLD.id),0),
                        CAST(strftime('%s','now') AS REAL));
            END''')


def scope(account, chat):
    cid = _id(chat)
    return account, cid, cid+'@goofish'


def boundary(db, account, chat):
    with db.lock:
        row = db.conn.execute('''SELECT MAX(last_id),MAX(cleared_at) FROM ai_memory_reset
            WHERE cookie_id=? AND chat_id IN (?, '')''', (account, _id(chat))).fetchone()
        return row[0] or 0, row[1] or 0


def latest(db, account, chat, *, include_hidden=False):
    with db.lock:
        return db.conn.execute('''SELECT MAX(id) FROM chat_messages
            WHERE cookie_id=? AND chat_id IN (?,?) AND (ai_visible=1 OR ?)''',
            (*scope(account,chat),include_hidden)).fetchone()[0] or 0


def match_current(db, account, chat, buyer, message):
    with db.lock:
        row_id = latest(db,account,chat)
        match = db.conn.execute('''SELECT 1 FROM chat_messages WHERE id=? AND direction=2
            AND sender_id IN (?,?) AND content=?''',(row_id,_id(buyer),_id(buyer)+'@goofish',message)).fetchone()
        return row_id if match else None


def reset(db, account, chat):
    cid = _id(chat)
    if not _known(cid):
        raise ValueError('请选择有效会话')
    with db.lock, db.conn:
        db.conn.execute('''INSERT OR REPLACE INTO ai_memory_reset VALUES (?,?,?,?)''',
                        (account, cid, latest(db,account,cid,include_hidden=True), time.time()))
        getattr(db, '_ai_previews', {}).pop((account,cid), None)


# Diagnostic only. Store the redacted conversation slice, never keys, custom prompts or product data.
def preview(db, account, chat, snapshot=None):
    key = account, _id(chat)
    with db.lock:
        if not hasattr(db, '_ai_previews'):
            db._ai_previews = OrderedDict()
        cache = db._ai_previews
        now = time.time()
        while cache and next(iter(cache.values()))[0] < now - 1800:
            cache.popitem(last=False)
        if snapshot is not None:
            cache.pop(key, None)
            cache[key] = now, snapshot, boundary(db,*key)
            if len(cache) > 128:
                cache.popitem(last=False)
        entry = cache.get(key)
        if entry and entry[2] == boundary(db,*key):
            return entry[1]
        return None


_SECRET = re.compile(r'(?i)(?:密码|口令|卡密|授权码|验证码|提取码|兑换码|收货地址|身份证|密钥|access.token|api.key|password|cookie\s*[:=]).*')
_PRIVATE = re.compile(r'(?i)https?://[^\s]+|[\w.+-]+@[\w.-]+\.\w+|(?:\+?86[- ]?)?1[3-9]\d[- ]?\d{4}[- ]?\d{4}|(?<!\d)\d{6,}X?|[a-z0-9_=-]{24,}|sk-[a-z0-9_-]{8,}')


def clean(text, size=1200):
    value = ' '.join(str(text or '').split())
    value = _PRIVATE.sub('[已隐藏]', _SECRET.sub('[敏感内容已隐藏]', value))
    return value if len(value) <= size else value[:size//2]+'…'+value[-size//2:]


_TAGS = (
    ('报价', re.compile(r'\d+(?:\.\d+)?\s*[块元]|[¥￥]\s*\d|报价|底价|最低|优惠|价格|包邮')),
    ('履约', re.compile(r'发货|快递|送达|退货|售后|保修|答应|承诺|赠送|保证')),
    ('规格与需求', re.compile(r'需要|想要|改成|换成|型号|版本|颜色|尺寸|[大小中]号|[色码寸]|苹果|安卓|适配|支持')),
    ('购买进度', re.compile(r'已经|下单|拍了|收到|付款|确认|取消|不要了|不买|订了')),
    ('问题', re.compile(r'怎么|什么|吗|能否|[？?]')),
)


def label(row):
    return '买家' if row['role']=='user' else '卖家·'+row.get('source','客服')


def compact(rows, opts):
    """Bound the prompt; keep recent verbatim turns plus attributed extracts from older turns."""
    recent = deque()
    extracts = {}
    total = rounds = 0
    previous = None
    if opts['enabled']:
        for row in rows:
            rounds += int(row['role']=='user' and previous!='user')
            previous = row['role']
            recent.append(row)
            total += len(row['content'])
            while len(recent)>opts['limit'] or total>12000:
                old = recent.popleft()
                total -= len(old['content'])
                if not opts['summary']:
                    continue
                tag = next((k for k,pattern in _TAGS if pattern.search(old['content'])), '其他')
                if old['role']=='assistant' and re.search(r'\d+(?:\.\d+)?\s*[块元]|[¥￥]\s*\d',old['content']):
                    tag = '明确报价'
                # Keep human commitments distinct from model answers. New evidence supersedes old.
                name = label(old)
                key = (tag, name)
                extracts.pop(key, None)
                extracts[key] = f"{tag} · {name}：{clean(old['content'],160)}"
    return list(recent), list(extracts.values()), rounds


def transcript(db, account, chat, start, stop):
    """Read in small ordered pages without holding the writer lock for the whole conversation."""
    while start < stop:
        with db.lock:
            rows = db.conn.execute('''SELECT id,sender_id,item_id,direction,reply_source,content_type,
                substr(content,1,4096),platform_id,ai_visible,unixepoch(created_at)
                FROM chat_messages WHERE cookie_id=? AND chat_id IN (?,?) AND id>? AND id<=?
                ORDER BY id LIMIT 256''', (*scope(account,chat), start, stop)).fetchall()
        if not rows:
            break
        for row in rows:
            yield row
        start = rows[-1][0]


def chat_history(db, account, chat, buyer, item, opts, start, stop, remote=()):
    buyer, item = _id(buyer), _id(item)
    if not _known(buyer) or not _known(_id(chat)):
        return
    active_buyer = active_item = ''
    seen = set()
    local = transcript(db,account,chat,start,stop)
    first = next(local,None)
    # Only prepend an earlier remote prefix. Never import a conflicting local or skipped message.
    if opts['remote'] and opts['manual'] and opts['rules']:
        for row in remote:
            if row[7] and row[7] in seen:
                continue
            if first and (not first[-1] or row[-1] >= first[-1]):
                continue
            if row[3] == 1 and not active_buyer:
                active_buyer = buyer
            if row[3] == 2:
                active_buyer = _id(row[1])
            if row[7]:
                seen.add(row[7])
            if active_buyer==buyer and _id(row[2])==item:
                yield {'role':'user' if row[3]==2 else 'assistant','source':'历史','content':clean(row[6])}
    if not first:
        return
    from itertools import chain
    for _,sender,product,direction,source,kind,text,uid,visible,_ in chain([first],local):
        if uid and uid in seen:
            continue
        if uid:
            seen.add(uid)
        product = _id(product)
        if direction==2:
            if not visible:
                continue
            if active_buyer != _id(sender):
                active_item = ''
            active_buyer = _id(sender)
            if _known(product):
                active_item = product
        elif direction!=1:
            continue
        if not visible or kind not in (0,1) or not text or active_buyer!=buyer:
            continue
        if direction==1:
            if source=='手动' and not opts['manual']:
                continue
            if source not in ('AI','手动') and not opts['rules']:
                continue
            if source not in ('AI','手动','关键词','默认','指定商品'):
                continue
        actual = product if _known(product) else active_item
        if opts['separate_items'] and actual != (item if _known(item) else ''):
            continue
        text = clean(text)
        if not text or text.startswith(('[系统消息]', '[图片]', '__IMAGE_SEND__')):
            continue
        if not opts['separate_items'] and actual and actual!=item:
            text = '【其他商品，价格与承诺不适用】' + text
        yield {'role':'user' if direction==2 else 'assistant','source':source or '买家','content':text}


def visible_incoming(db, row_id, account, platform_id):
    """Only one incoming row per platform message may enter a conversation, even after restart."""
    if not row_id:
        return True
    uid = str(platform_id).strip() if platform_id else None
    with db.lock, db.conn:
        if uid:
            current = db.conn.execute(
                'SELECT chat_id FROM chat_messages WHERE cookie_id=? AND id=?',
                (account, row_id)).fetchone()
            if not current:
                return False
            duplicate = db.conn.execute(
                'SELECT 1 FROM chat_messages WHERE cookie_id=? AND chat_id IN (?,?) '
                'AND platform_id=? AND ai_visible=1 AND id<>? LIMIT 1',
                (*scope(account,current[0]), uid, row_id)).fetchone()
            if duplicate:
                return False
        changed = db.conn.execute(
            'UPDATE chat_messages SET ai_visible=1, platform_id=? WHERE id=? AND cookie_id=?',
            (uid, row_id, account))
        return changed.rowcount == 1


def effective_item(db, account, chat, buyer, item):
    if item == '未知商品':
        item = None
    if _known(_id(item)) or not _known(_id(buyer)) or not _known(_id(chat)):
        return item
    with db.lock:
        start = boundary(db,account,chat)[0]
        rows = db.conn.execute('''SELECT item_id,sender_id FROM chat_messages WHERE cookie_id=?
            AND chat_id IN (?,?) AND id>? AND direction=2 AND ai_visible=1
            AND created_at >= datetime('now','-30 minutes') ORDER BY id DESC LIMIT 50''',
            (*scope(account,chat), start)).fetchall()
    for product, sender in rows:
        if _id(sender) != _id(buyer):
            return item
        if _known(_id(product)) and _id(product) not in ('未知商品', 'test_item'):
            return _id(product)
    return item


def earlier_remote(body, account, chat, buyer, seller, item, before):
    from reply_server import _normalize_remote_message_model_record, _safe_json_loads
    rows, seen = [], set()
    for model in reversed(body.get('userMessageModels') or []):
        message = model.get('message') or {}
        ext = _safe_json_loads(message.get('extension')) or {}
        ref = ext.get('reminderUrl') or ''
        product = ext.get('itemId') or parse_qs(urlsplit(ref).query).get('itemId',[None])[0]
        record = _normalize_remote_message_model_record(model,account,chat,seller,product)
        if not record or record['content_type'] != 1 or _id(record['item_id']) != _id(item):
            continue
        who = _id(record['sender_id'])
        if who not in (_id(buyer),_id(seller)) or not record.get('created_at'):
            continue
        ts = datetime.fromisoformat(record['created_at']).replace(tzinfo=timezone(timedelta(hours=8))).timestamp()
        text = record['content'].strip()
        if ts>=before or not text or text.startswith('['):
            continue
        uid = str(message.get('id') or model.get('messageId') or model.get('msgId') or '')
        key = uid or (ts,who,text)
        if key in seen:
            continue
        seen.add(key)
        rows.append((None,who,item,1 if who==_id(seller) else 2,None,1,text,uid,1,ts))
    return sorted(rows,key=lambda row:row[-1])


async def supplement(live, db, chat, buyer, item, opts):
    """Optional short prefix only. Never re-import locally excluded or cleared conversation rows."""
    acc = live.cookie_id
    if not (opts['enabled'] and opts['remote'] and opts['manual'] and opts['rules']
            and _known(_id(item)) and _known(_id(buyer)) and live._feature_enabled('chat')):
        return []
    if boundary(db,acc,chat)[1]:
        return []
    with db.lock:
        count, before = db.conn.execute('''SELECT COUNT(*),MIN(unixepoch(created_at)) FROM chat_messages
            WHERE cookie_id=? AND chat_id IN (?,?)''',scope(acc,chat)).fetchone()
    if not before or count>=opts['limit']:
        return []
    try:
        body = await asyncio.wait_for(live.list_conversation_messages_page(
            _id(chat),start_timestamp=int(before*1000)-1,limit=opts['limit']-count),timeout=3)
        return earlier_remote(body,acc,chat,buyer,live.myid,item,before)
    except Exception:
        logger.warning('AI 历史补查不可用，使用本地上下文')
        return []
