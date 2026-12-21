"""Read only explicit recipient fields from the seller's matching order."""
import re
from urllib.parse import urlsplit, parse_qs

API = 'mtop.idle.web.trade.order.detail'
MASK = re.compile(r'[*＊●•×]|[xX]{3,}')
PHONE = re.compile(r'[+()（）\d *＊●•×xX#转-]{5,36}')
LIMITS = {'name': 64, 'phone': 36, 'address': 320}
LABELS = {
    'name': ('收货人姓名', '收件人姓名', '收货人', '收件人'),
    'phone': ('收货人手机号', '收件人手机号', '收件人电话', '收货人电话', '收货电话', '联系电话', '手机号码', '手机号', '联系方式', '电话', '手机'),
    'address': ('收货地址', '收件地址', '详细地址'),
}
FIELDS = {
    'name': ('receiverName', 'recipientName', 'consigneeName', 'receiveName', 'buyerReceiveName',
             'consignee', 'receiver', '收货人', '收件人'),
    'phone': ('receiverMobile', 'receiverPhone', 'receiverTel', 'recipientPhone', 'consigneePhone',
              'consigneeMobile', 'receivePhone', 'receiveMobile', 'receiverMobilePhone', 'receiverPhoneNumber', 'buyerReceiveMobile', 'buyerMobile', 'buyerPhone', '收货电话'),
    'address': ('receiverAddress', 'receiverFullAddress', 'receiveAddress', 'recipientAddress',
                'consigneeAddress', 'shippingAddress', 'buyerReceiveAddress', 'deliveryAddress', 'buyerAddress', '收货地址', '收件地址'),
}
LOCAL = {
    'name': ('name', 'contactName', 'fullName', 'userName', 'realName', '联系人', '姓名'),
    'phone': ('mobile', 'phone', 'phoneNumber', 'mobilePhone', 'mobileNo', 'tel', 'contactPhone', 'telephone'),
    'address': ('fullAddress', 'address', 'detailAddress', 'addressDetail', 'addressText', 'addressDetails', 'detail', 'fullAddr', 'detailAddr'),
}
REGIONS = (('provinceName', 'province', 'receiverState', 'state'), ('cityName', 'city', 'receiverCity'),
           ('districtName', 'district', 'areaName', 'area', 'receiverDistrict'), ('townName', 'town', 'streetName'))
# No arbitrary tree walk. Sender, return, item description and recommendations are out of scope.
CONTAINERS = {'orderinfo', 'sellerorderinfo', 'logistics', 'logisticsinfo', 'orderlogistics',
              'orderlogisticsinfo', 'delivery', 'deliveryinfo', 'shippinginfo', 'expressinfo', 'commondata'}
RECIPIENT = {'receiver', 'recipient', 'receiverinfo', 'receiveinfo', 'consignee', 'consigneeinfo',
             'buyeraddress', 'buyeraddressinfo', 'receiveaddress', 'receiveraddress', 'receiveraddressinfo',
             'receiveaddressinfo', 'deliveryaddress', 'shippingaddress', 'address', 'addressinfo',
             'orderaddress', 'orderaddressinfo', 'logisticsaddress', 'consigneeaddress', 'recipientinfo',
             'orderreceiver', 'orderreceiverinfo', 'orderreceiveaddress', 'recipientaddress',
             'deliveryaddressinfo', 'shippingaddressinfo', 'buyerreceiveaddress'}


def clean(key, value):
    if not isinstance(value, (str, int)) or isinstance(value, bool):
        return ''
    text = ' '.join(str(value).split())
    if (not text or len(text) > LIMITS[key] or re.search(r'[<>\x00-\x1f]|https?://', text, re.I)
            or text.lower() in {'-', '--', 'null', 'none', '暂无', '未知', '未填写', '不需要发货', '无需物流', '查看完整地址'}):
        return ''
    if key == 'phone' and (not PHONE.fullmatch(text) or len(re.findall(r'[\d*＊●•×xX]', text)) < 5):
        return ''
    if key == 'address' and len(text) < 3:
        return ''
    return text


def _key(value):
    return str(value).replace('_', '').lower().removesuffix('vo')


_PRIVATE_KEYS = RECIPIENT | {_key(alias) for aliases in FIELDS.values() for alias in aliases}
_PRIVATE_LABELS = {label for labels in LABELS.values() for label in labels} | {'收货信息', '收件信息', '收货人信息'}


def is_recipient_field(key):
    return _key(key) in _PRIVATE_KEYS


def is_recipient_block(node):
    if not isinstance(node, dict):
        return False
    if _key(node.get('render') or node.get('type') or '') in RECIPIENT:
        return True
    return any(str(node.get(k) or '').strip().rstrip('：:') in _PRIVATE_LABELS
               for k in ('label', 'title', 'name'))


def _fields(node, local):
    source = {_key(k): v for k, v in node.items()}

    def pick(key, names):
        for alias in names:
            raw = source.get(_key(alias))
            if isinstance(raw, dict):
                raw = raw.get('value') or raw.get('text')
            value = clean(key, raw)
            if value:
                return value
        return ''

    row = {k: pick(k, FIELDS[k] + (LOCAL[k] + LABELS[k] if local else ())) for k in LIMITS}
    if row['address'] and (local or any(_key(k) in source for k in FIELDS['address'])):
        prefix = ''
        for names in REGIONS:
            part = pick('name', names if local else [k for k in names if k.startswith('receiver')])
            if part and not part.isdigit() and part not in prefix and part not in row['address']:
                prefix += part
        row['address'] = clean('address', prefix + row['address'])
    return {k: v for k, v in row.items() if v}


def _candidate(row):
    # Never infer a recipient from the buyer's nickname, profile or a bare phone number.
    return bool(row.get('address') or (row.get('name') and row.get('phone')))


def _combine(rows):
    # Keep a single coherent record. Do not pair a phone from one component
    # with an unrelated address from another, even for the same order.
    result = {}
    for row in rows:
        if row is None or any(k in result and result[k] != v for k, v in row.items()):
            return None
        result.update(row)
    return result


def _consistent(rows):
    result = _combine(rows)
    if result is None:
        return None
    return result if _candidate(result) and result in rows else {}


def _same_order(node, order_id):
    return all(str(node[k]).strip() == order_id for k in ('orderId', 'bizOrderId') if node.get(k))


def _rows(node, order_id, local=False, depth=0):
    if not isinstance(node, dict) or depth > 4 or not _same_order(node, order_id):
        return
    direct = _fields(node, local)
    fields = [direct] if direct else []
    for key, child in node.items():
        kind = _key(key)
        if kind in RECIPIENT or (local and kind == 'data'):
            if isinstance(child, dict) and _same_order(child, order_id):
                # Address details and receiver contact may be siblings in a single block.
                nested = list(_rows(child, order_id, True, depth + 1))
                if local or (direct and len(nested) == 1 and kind.endswith('address')):
                    fields.extend(nested)
                else:
                    yield from nested
        elif kind in CONTAINERS:
            yield from _rows(child, order_id, False, depth + 1)
        elif local and kind in ('rows', 'items', 'infolist', 'list') and isinstance(child, list):
            for item in child[:16]:
                if isinstance(item, dict) and _same_order(item, order_id):
                    label = str(item.get('label') or item.get('title') or '').strip().rstrip(':：')
                    for field, names in LABELS.items():
                        if label in names:
                            value = clean(field, item.get('value') or item.get('text'))
                            if value:
                                fields.append({field: value})
    if fields:
        yield _combine(fields)


def from_data(data, order_id):
    if not isinstance(data, dict) or not order_id or not _same_order(data, order_id):
        return {}
    rows = list(_rows(data, order_id))
    components = data.get('components')
    if isinstance(components, list):
        for c in components[:60]:
            if not isinstance(c, dict) or not _same_order(c, order_id):
                continue
            kind = _key(c.get('render') or c.get('type') or '')
            if kind in RECIPIENT or kind in CONTAINERS or not kind:
                rows.extend(_rows(c.get('data'), order_id, kind in RECIPIENT))
    return _consistent(rows)


def detail_matches(url, payload, order_id):
    parsed = urlsplit(url)
    host = parsed.hostname or ''
    if parsed.scheme != 'https' or not any(host == h or host.endswith('.' + h)
                                            for h in ('goofish.com', 'taobao.com', 'idlefish.com')):
        return False
    if API not in parsed.path.lower() or not isinstance(payload, dict) or payload.get('api') != API:
        return False
    ret, data = payload.get('ret'), payload.get('data')
    return (isinstance(ret, list) and bool(ret) and all(str(s).startswith('SUCCESS::') for s in ret)
            and isinstance(data, dict) and bool(order_id)
            and str(data.get('orderId') or data.get('bizOrderId') or '').strip() == order_id
            and all(str(obj[k]).strip() == order_id for obj in (data, payload)
                    for k in ('orderId', 'bizOrderId') if obj.get(k)))


_LABEL = re.compile(r'(?:^|[\s，,])(' + '|'.join(sorted(
    (s for labels in LABELS.values() for s in labels), key=len, reverse=True)) + r')\s*[:：]\s*')
_CONTACT = re.compile(r'([^\s，,：:]{1,24})[\s，,]+(\+?[\d*＊×xX][\d*＊×xX ()（）#转-]{5,34})')


def from_page(url, text, order_id, matched):
    """Fallback for explicit seller order fields. Never scan unrelated lines for numbers."""
    parsed = urlsplit(url)
    query = parse_qs(parsed.query)
    if (parsed.scheme != 'https' or parsed.hostname != 'www.goofish.com' or parsed.path != '/order-detail'
            or query.get('orderId') != [order_id] or query.get('role') != ['seller']):
        return {}
    numbers = re.findall(r'(?:^|\n)\s*订单(?:编号|号|ID)\s*[:：]?\s*(\d{8,})', text, re.I)
    if (not numbers and not matched) or any(n != order_id for n in numbers):
        return {}
    rows = []
    lines = [line.strip() for line in text.splitlines() if line.strip()][:240]
    boundary = re.compile(r'^(?:退货|寄件|发货|订单|商品|物流|卖家|买家|复制|修改|查看|实付|推荐|备注|留言|支付|运费)')
    section = re.compile(r'^(?:收货信息|收件信息|收货人信息|收货地址|收件地址|收货人|收件人)(?:[:：\s]|$)')
    i = 0
    while i < len(lines):
        if not section.match(lines[i]):
            i += 1
            continue
        block = [lines[i]]
        i += 1
        while i < len(lines) and len(block) < 8 and not boundary.match(lines[i]):
            if lines[i].rstrip(':：') in ('收货信息', '收件信息', '收货人信息'):
                break
            block.append(lines[i])
            i += 1
        values = []
        def add(field, value):
            value = clean(field, value)
            if value:
                values.append({field: value})

        for j, part in enumerate(block):
            following = block[j + 1] if j + 1 < len(block) else ''
            if part in _PRIVATE_LABELS:
                part += '：'
            hits = list(_LABEL.finditer(part))
            for n, hit in enumerate(hits):
                field = next(k for k in LABELS if hit[1] in LABELS[k])
                value = part[hit.end():hits[n+1].start() if n+1 < len(hits) else None].strip()
                if not value and not _LABEL.match(following) and following not in _PRIVATE_LABELS:
                    value = following
                contact = _CONTACT.fullmatch(value)
                if field in ('name', 'address') and contact:
                    add('name', contact[1])
                    add('phone', contact[2])
                else:
                    add(field, value)
            contact = _CONTACT.fullmatch(part)
            if contact and j:
                add('name', contact[1])
                add('phone', contact[2])
                if (following and following not in _PRIVATE_LABELS and not _LABEL.match(following)
                        and re.search('[省市区县镇街村路号楼室]', following)):
                    add('address', following)
        row = _combine(values)
        if row is None:
            return {}
        if _candidate(row):
            rows.append(row)
    return _consistent(rows) or {}
