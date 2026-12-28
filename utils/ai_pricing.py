"""Deterministic quotes for a single seller's item. Never derive prices from chat or orders."""
from dataclasses import dataclass
import json
import re
import unicodedata

from pydantic import BaseModel, ConfigDict, Field, field_validator

from utils.ai_item_context import _price, cached_sku_groups


def key(text):
    return re.sub(r'\s+', '', unicodedata.normalize('NFKC', text)).casefold()


def amount(value):
    price = _price(value)
    return price.rstrip('0').rstrip('.') if price else ''


class Offer(BaseModel):
    model_config = ConfigDict(extra='forbid', str_strip_whitespace=True)
    name: str = Field(min_length=1, max_length=303)
    alias: str = Field(default='', max_length=60)
    price: str = Field(max_length=12)

    @field_validator('price')
    @classmethod
    def valid_price(cls, value):
        result = amount(value)
        if not result:
            raise ValueError('请填写非负的元价，最多保留两位小数')
        return result

    @field_validator('name', 'alias')
    @classmethod
    def label(cls, value):
        if re.search(r'[\x00-\x1f<>]|https?://|__IMAGE_SEND__',value,re.I):
            raise ValueError('请填写简短的公开规格名称')
        return value


def validate(offers):
    used = set()
    for row in offers:
        for label in (row.name, row.alias):
            if not label:
                continue
            if key(label) in used:
                raise ValueError('规格名和简称不能重复')
            used.add(key(label))


def snapshot(db, account, item):
    with db.lock:
        row = db.conn.execute('''SELECT c.user_id,i.is_multi_spec,i.item_detail,k.specs,k.prices,i.sku_specs_json
            FROM cookies c JOIN item_info i ON i.cookie_id=c.id AND i.item_id=?
            LEFT JOIN sku_catalog k ON k.owner=c.user_id AND k.account=c.id AND k.item=i.item_id
            WHERE c.id=?''',(item,account)).fetchone()
    return tuple(row) if row else (None,False,None,None,None,None)


def catalog(db, account, item, owner=None):
    """Scope includes the owner. Unlabelled prices and unrecognized monetary units are unknown."""
    from utils.sku_delivery import collect_payload
    uid,multi,detail,specs,prices,cached = snapshot(db,account,item)
    if not uid or (owner is not None and uid!=owner) or not db.access.allows(uid,'items','ai'):
        return bool(multi or specs), []
    # A legacy name-only cache can be completed only by the same full property/value pair.
    detail_rows = collect_payload(detail,item,trusted=True,priced=True)
    # 与上下文展示共用同一份商品缓存。只在详情缺失时补充，不能覆盖已核实报价。
    if not detail_rows:
        detail_rows = [(group, price) for group, price, _ in cached_sku_groups(cached)]
    if specs:
        try:
            groups = json.loads(specs)
            values = json.loads(prices or '[]')
            if not isinstance(groups,list) or not isinstance(values,list):
                raise ValueError
            legacy = not values
            if not legacy and len(values)!=len(groups):
                return True, []
            if legacy:
                values = [None]*len(groups)
            def identity(group):
                return tuple(sorted((p['name'],p['value']) for p in group))
            by_spec = {identity(g):v for g,v in detail_rows}
            pairs = [(g,by_spec.get(identity(g)) if legacy else price)
                     for g,price in zip(groups,values)]
        except (TypeError,ValueError,KeyError):
            return True, []
    else:
        pairs = detail_rows
    found = {}
    for group,price in pairs:
        try:
            name = ' / '.join(p['value'].strip() for p in group)
            if not name or len(name)>303 or re.search(r'[\x00-\x1f<>]|https?://|__IMAGE_SEND__',name,re.I):
                continue
        except (TypeError,AttributeError,KeyError):
            continue
        ident = key(name)
        value = amount(price)
        if ident in found and found[ident]['price']!=value:
            value = ''
        found[ident] = dict(name=name,price=value)
    return bool(multi or pairs), list(found.values())


@dataclass(frozen=True)
class Variant:
    name: str
    price: str
    alias: str = ''


def combine(synced, overrides):
    result = {key(v['name']):Variant(**v) for v in synced}
    for row in overrides:
        result[key(row.name)] = Variant(row.name,row.price,row.alias)
    return list(result.values())


ASK = re.compile(
    r'多少钱|多少[元块米]|几[元块米]|价[格钱]|价位|售价|卖价|单价|报价|什么价|啥价|咋卖|怎么卖|'
    r'怎么收[费钱]|收费吗|什么费用|费用多少|要多少钱|卖多少|多少出|哪[款个]价|最低价|贵多少|差价|'
    r'便宜点|能优惠|打几折|最低多少|多少能出|多钱|几钱|贵吗|免费吗|划算吗|贵不贵|price|howmuch')
NUMBER = re.compile(
    r'(?<![\da-z.])(?<!安卓)(?<!苹果)(?<!版本)\d{1,8}(?:\.\d{1,2})?'
    r'(?!\d|[.]\d|天|年|个|小时|分钟|人|次|级|区|台|种|版本|[a-z])')
MONEY = re.compile(r'[￥¥]\s*\d|\d\s*[块元]|[一二三四五六七八九十百千两]+\s*[元块]|免费|不收钱|不收费')
CHECK = re.compile(r'是|对[吗吧不]|哪[款个种]|包含|包括|带|含|能[买拿开]|买到|拍的|可[以不]|行吗|对应|有[没吗]|为啥|为什么|拿下|出吗|能出')
SHORT = re.compile(r'(?:那|这个|那个|这款|那款|这|要|我要|想要|就|只要|单|带|含|加|的|版|款|多少|呢|啊|吗|嘛|么|吧|呀|钱|啥价|什么价|[?？。，,！!~～])*')


CONFIRM = re.compile(r'(?:你|真的|是|没)?(?:确定|确认|没错|对|真的|这个价|多少来着)(?:是|吗|嘛|吧|么|啊|呢|的|[?！!。])*')


def matches(rows,text):
    """Longest explicit name first. A shared component must never pick the first SKU."""
    full = {}
    parts = {}
    for row in rows:
        for word in (row.name,row.alias):
            if word:
                full.setdefault(key(word),set()).add(row)
        if '+' in key(row.name):
            full.setdefault(key(row.name).replace('+','加'),set()).add(row)
        for part in re.split(r'[+/＋]',row.name):
            if len(key(part))>=2:
                parts.setdefault(key(part),set()).add(row)
    found = set()
    rest = text
    for word in sorted(set(full)|set(parts),key=len,reverse=True):
        if not word or word not in rest:
            continue
        if word.isascii() and word.isalnum():
            pattern = r'(?<![a-z0-9])'+re.escape(word)+r'(?![a-z0-9])'
            replaced = re.sub(pattern,' ',rest)
            if rest==replaced:
                continue
            rest = replaced
        else:
            rest = rest.replace(word,' ')
        found.update(full.get(word) or parts[word])
    return [row for row in rows if row in found],rest.replace(' ','')


def numbers(text):
    return {price for x in NUMBER.findall(text) if (price := amount(x))}


def price_question(text, hits, rest, rows):
    if ASK.search(text) or MONEY.search(text):
        return True
    if hits and re.search(r'多少[呢啊吗呀钱?？]*$|[啥什么]价|怎么卖|^价[呢吗?]*$',rest):
        return True
    if re.fullmatch(r'(?:这个|那个|一共|那|要|是|卖|得|总共|价格)*多少[呢啊吗呀钱?？]*',text):
        return True
    nums = numbers(rest)
    return bool(nums and (hits or CHECK.search(text) or
                any(r.price in nums for r in rows) or re.fullmatch(r'\d+(?:\.\d+)?[?？]*',rest)))


def render(rows):
    if not rows:
        return '这款有不同规格，具体价格需要卖家确认。'
    if len(rows)>5 or sum(len(r.name) for r in rows)>220:
        return '这款有多种规格，想问哪一种的价格呢？'
    return '，'.join(r.name + (' '+r.price+' 元' if r.price else '的价格需要卖家确认') for r in rows)+'。'


def quote(rows, current, context):
    text = key(current)
    hits,rest = matches(rows,text)
    question = price_question(text,hits,rest,rows)
    # Inherit only the same buyer's recent choice, never the model's previous price.
    confirm = CONFIRM.fullmatch(text)
    followup = bool(confirm or (hits and len(rest)<=40 and SHORT.fullmatch(rest)))
    if question or followup:
        for turn in reversed(context[-8:]):
            if turn['content'].startswith('【其他商品'):
                break
            if turn['role']!='user':
                continue
            previous = key(turn['content'])
            # Short confirmations and acknowledgements do not change the subject.
            if CONFIRM.fullmatch(previous) or re.fullmatch(r'(?:好[的吧]?|哦+|嗯+|知道了|明白了)[。!]*',previous):
                continue
            earlier,left = matches(rows,previous)
            if not hits and len(earlier)==1 and not re.search('哪款|哪个|分别|所有|各自|都多少',text):
                hits = earlier
            if followup and price_question(previous,earlier,left,rows):
                if confirm:
                    return quote(rows,previous,[])
                question = True
            break
    if not question:
        return None
    nums = numbers(rest)
    if hits and re.search('不带|不要|不含|不包括|去掉|除了|不需要',text):
        return render(rows)
    if re.search('差价|差多少|多花|多付|加多少钱|贵多少',text):
        return render(rows)
    if nums and hits and not all(row.price in nums for row in hits):
        # Correct a false premise by naming the alternative that actually costs this amount.
        also = [row for row in rows if row.price in nums and row not in hits]
        if len(also)==len(hits)==len(nums)==1 and hits[0].price:
            return f'{also[0].price} 元对应{also[0].name}，{hits[0].name}是 {hits[0].price} 元。'
        return render(also+hits if len(also)+len(hits)<=5 else hits)
    if nums and not hits:
        exact = [row for row in rows if row.price in nums]
        if exact:
            return render(exact)
    return render(hits or rows)


def for_prompt(info,rows):
    # Keep known quantities, but never leave a second, conflicting price table in the prompt.
    quantities = {}
    for raw in info.get('sku_rows') or []:
        values = ' / '.join(part.partition(': ')[-1] for part in raw['spec'].split(' / '))
        quantities[key(values)] = raw.get('quantity')
    table = [dict(spec=v.name + ('（简称'+v.alias+'）' if v.alias else ''),
                  price=v.price or None, quantity=quantities.get(key(v.name))) for v in rows[:50]]
    return dict(info,is_multi_spec=True,sku_rows=table,price='未知')


def check_answer(rows, current, reply):
    """Any generated monetary claim is replaced with the verified mapping, including stale FAQs."""
    text = key(reply)
    hits,rest = matches(rows,text)
    nums = numbers(rest)
    if (MONEY.search(text) or (nums and (hits or ASK.search(text) or
            any(v.price in nums for v in rows) or re.fullmatch(r'\d+(?:\.\d+)?[。!！~]*',text)))):
        selected,_ = matches(rows,key(current))
        return render(selected or rows)
    return reply
