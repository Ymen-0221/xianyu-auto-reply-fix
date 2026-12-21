"""Product knowledge is seller-approved. Only fixed topic labels cross chat boundaries."""
from collections import Counter, defaultdict
import json
import re
from urllib.parse import unquote, urlsplit

from pydantic import BaseModel, ConfigDict, Field, StrictInt, field_validator, model_validator

from utils import ai_memory, ai_pricing
from utils.ai_pause import _id, _known


def initialize(cursor):
    cursor.execute('''CREATE TABLE IF NOT EXISTS ai_product_knowledge (
        owner INTEGER NOT NULL, account TEXT NOT NULL, item TEXT NOT NULL,
        revision INTEGER NOT NULL, config TEXT NOT NULL,
        PRIMARY KEY(owner,account,item))''')
    cursor.execute('''CREATE TABLE IF NOT EXISTS ai_product_reviewed (
        owner INTEGER NOT NULL, account TEXT NOT NULL, item TEXT NOT NULL,
        chat TEXT NOT NULL, last_id INTEGER NOT NULL, PRIMARY KEY(owner,account,item,chat))''')
    cursor.execute('''CREATE INDEX IF NOT EXISTS idx_ai_product_recent
        ON chat_messages(cookie_id,item_id,id)''')
    cursor.execute('CREATE INDEX IF NOT EXISTS idx_ai_product_account ON chat_messages(cookie_id,id)')
    for name,event,condition in [('delete','DELETE',''),('transfer','UPDATE OF user_id','WHEN OLD.user_id IS NOT NEW.user_id')]:
        cursor.execute(f'''CREATE TRIGGER IF NOT EXISTS ai_product_{name} AFTER {event} ON cookies
            {condition} BEGIN
                DELETE FROM ai_product_knowledge WHERE account=OLD.id;
                DELETE FROM ai_product_reviewed WHERE account=OLD.id;
            END''')


TRIAL = re.compile(r'试玩|试用|体验(?:版|服|链接|地址|入口|一下|下|码)|演示(?:版|链接|地址|入口)|(?<![a-z])demo(?![a-z])|试一试|试试看|先试试|先玩一下|先玩玩|试下游戏|试试游戏',re.I)
LINK = re.compile(r'(?:https?://|www\.|[a-z0-9-]+\.[a-z]{2,}(?:/|\b))',re.I)
DECLINE = re.compile(r'(?:不(?:想|用|要|需要|打算)|无需|别|取消)(?:再|给我|发我|发|给|那个|这个|先|看|试|了|找|链接|试玩|试用|体验|啦|哈|$)|算了|不买了|不试了|不玩了|已经?收到|收到啦|不发了|不必了')
PROBLEM = re.compile(r'打不开|失效|过期|进不去|已(?:经)?试|试玩过|试用过|玩过|试过|玩不了|试不了|用不了|不能用|报错|闪退|玩完|结束|到期|扣费|取消|有毒|安全|病毒|被骗|不想|不要|不需要|不用了|别发|不能试|有问题|没法|不行|退款')
REQUEST = re.compile(r'链接|地址|入口|网址|发(?:我|个|下|一下|给)|给我|哪里|哪儿|在哪|怎么(?:玩|试|体验)|求|想|下载|有没|有无|提供|需要|先玩|可[以否]|能不能|能.{0,3}试|来个|先试|有.{0,8}[吗嘛么没不]')
DETAIL = re.compile(r'多久|多长|几天|多少|什么|支持|功能|区别|收费|限制|免费吗|价格|时长|次数|怎么用|激活|兼容|配置|能.{0,6}用吗|正式版|存档|为何|为什么|需要什么|需要付|要钱|能玩.{1,6}吗|怎么样')
NUDGE = re.compile(r'(?:那|你|请|麻烦|快点?|给我|可以|再|好[的啊]?|行|嗯|来|还|就|继续|帮我|想要|发|给|我|重新|找|有|链接|地址|网址|入口|这个|那个|一下|下|呢|咋样|怎么样|吗|呀|吧|了|没|个|看|在哪里|在哪|等着|怎么|不|收|到|[？?！!，,。~～\s])+')


def nudge(text):
    return len(text)<=32 and bool(NUDGE.fullmatch(text))


PROMISE = re.compile(
    r'耐心等|请等|等下哈|稍后再|(?:一会儿?|稍后|再|帮你|给你|给您|这就|等下)(?:去|就|再)?(?:发个|发一?下|补发|找找|找一?下)|我去(?:搜|翻|拿|弄|要|调|看)|(?:查|找|问|核实)(?:一?下|一?找).{0,10}(?:给|回|发)|'
    r'稍(?:微)?等|等一?下|等我|等会|等等|等哈|晚[点些]|过一会|回头|待会|过会|马上(?:给你|帮你|发你|发给|去找)|'
    r'(?:我|这边|帮你|给你|帮您|给您)(?:先|再|来|现在|马上|这就|需要|去|帮你|给你|帮您|给您|帮忙|找人){0,5}'
    r'(?:找|查|看看|看一?下|看一看|确认一下|问|核实|整理|发你|发给你|发给您|联系卖家)|'
    r'(?:找|查|确认|弄|拿)到.{0,8}(?:发|告诉|给|联系)|(?:稍后|一会儿?|随后|等下).{0,10}(?:发|给|回|说|找|补|通知|联系)|'
    r'已(?:经)?(?:帮你|给你|为你)?(?:发给你|发你|发送|私信|转交|转接)|去找(?:下|一下|找)|(?:链接|地址).{0,8}(?:发你|发过去|发给你|给你发)')
NO_LINK = '暂时没有可发的试玩链接，需要卖家确认。'
NO_INFO = '现有资料里没有这个信息，需要卖家确认。'
TOPICS = {
    '试玩与体验': TRIAL,
    '试玩无法打开': re.compile(r'(试玩|体验版|试用).{0,10}(打不开|闪退|失效|进不去|报错)'),
    '试玩时长': re.compile(r'(试玩|体验版|试用).{0,10}(多久|几天|多长|时长)'),
    '安卓支持': re.compile('安卓|android',re.I),
    '苹果设备支持': re.compile('苹果|iphone|ipad|ios',re.I),
    '联机与多人玩法': re.compile('联机|联网|多人|双人'),
    '汉化与语言': re.compile('汉化|语言|中文'),
    '安装与下载': re.compile('安装|下载|解压|教程|部署'),
    '设备兼容': re.compile('支持|适配|兼容|苹果|安卓|手机|电脑|平板|windows|macos|ios',re.I),
    '版本与功能': re.compile('版本|功能|区别|联机|单机|中文|配置|语言|规格'),
    '使用期限': re.compile('有效期|多长时间|能用多久|永久|续费|到期'),
    '发货方式': re.compile('发货|多久发|怎么发|自动发|秒发|快递'),
    '售后与故障': re.compile('售后|保修|报错|闪退|打不开|失效|用不了|更新'),
    '价格': re.compile('多少钱|优惠|便宜|价格|最低|打折'),
}


def valid_item(item):
    return _known(_id(item)) and _id(item) not in ('未知商品','未知','null','undefined','test_item')


def normalized(text):
    return re.sub(r'[\s，,。.?？!！~～]+','',text).casefold()


def trial_intent(current, context):
    """Only the buyer's request can authorize sending a link, never a model suggestion."""
    text = re.sub(r'\s+', '', current)
    if not text or DECLINE.search(text) or PROBLEM.search(text) or LINK.search(text):
        return False
    if TRIAL.search(current):
        if DETAIL.search(text) and not re.search(r'(?:发|给|求).{0,7}(?:链接|地址|入口)',text):
            return False
        return bool(REQUEST.search(text) or re.fullmatch(
            r'(?:有|要|能|可以|求|想要|想|来个|先|发个|来|给个)?(?:试玩|试用|试试看|试试|试一试|体验|演示|demo)(?:版|服|一下|下|吗|呢|么|不|嘛|呀|吧|的|[?？!！。~～])*',text,re.I))
    if not nudge(text) or not re.search('发|找|链接|地址|入口|网址|没收到|好了|在哪|怎么样|咋样|给我|等着|还没|有了吗',text):
        return False
    recent = context[-4:]
    for row in reversed(recent):
        content = row['content']
        if content.startswith('【其他商品') or DECLINE.search(content):
            break
        if row['role']=='assistant' and '[已隐藏]' in content and not re.search(r'再发|重新发|没收到',text):
            break
        if TRIAL.search(content):
            if PROBLEM.search(content):
                break
            if row['role']=='user':
                return trial_intent(content,[])
            if re.search(r'(?:没有|不提供|不支持)(?:免费)?(?:试玩|试用|体验)',content):
                break
            if PROMISE.search(content) or content==NO_LINK or ('[已隐藏]' in content and re.search('再发|重新发|没收到',text)):
                return True
        if row['role']=='user' and not nudge(content):
            break
    return False


def sensitive(text):
    return (ai_memory.clean(text,2000) != ' '.join(text.split()) or LINK.search(text)
            or re.search(r'微信|手机号|订单号|电话|住址|收件|账号|付款码|联系我|加我|密钥|核销|卡号|[＠@]|__IMAGE_SEND__',text,re.I))


class Answer(BaseModel):
    model_config = ConfigDict(extra='forbid',str_strip_whitespace=True)
    question: str = Field(min_length=2,max_length=100)
    answer: str = Field(min_length=2,max_length=400)

    @model_validator(mode='after')
    def public_only(self):
        if not normalized(self.question) or not normalized(self.answer) or sensitive(self.question) or sensitive(self.answer) or PROMISE.search(self.answer):
            raise ValueError('请使用不含隐私、网址和延后承诺的公开问答')
        return self


class Knowledge(BaseModel):
    model_config = ConfigDict(extra='forbid',str_strip_whitespace=True)
    revision: StrictInt = Field(ge=0,le=2**53-1)
    trial_url: str = Field(default='',max_length=800)
    answers: list[Answer] = Field(default_factory=list,max_length=30)
    prices: list[ai_pricing.Offer] = Field(default_factory=list,max_length=100)

    @field_validator('trial_url')
    @classmethod
    def public_link(cls,value):
        if value:
            url = urlsplit(value)
            if (url.scheme!='https' or not url.hostname or '.' not in url.hostname
                    or url.username is not None or url.password is not None or url.port not in (None,443)
                    or re.search(r'[\s\\<>"\x00-\x1f]|(?:token|password|secret|signature|access_key|auth|ticket|credential|pwd|passwd|code_secret)=',unquote(value),re.I)):
                raise ValueError('请填写固定的公开 HTTPS 试玩地址，不要使用临时凭据')
        return value

    @model_validator(mode='after')
    def unique(self):
        ai_pricing.validate(self.prices)
        if len({normalized(r.question) for r in self.answers}) != len(self.answers):
            raise ValueError('请合并相同问题')
        return self


def read(db, account, item, owner=None):
    with db.lock:
        row = db.conn.execute('''SELECT c.user_id,i.item_title,k.config FROM cookies c
            JOIN item_info i ON i.cookie_id=c.id AND i.item_id=?
            LEFT JOIN ai_product_knowledge k ON k.owner=c.user_id AND k.account=c.id AND k.item=i.item_id
            WHERE c.id=?''',(item,account)).fetchone()
        if not row or not valid_item(item) or (owner is not None and row[0]!=owner):
            if owner is not None:
                raise ValueError('找不到商品，请先同步商品资料')
            return None, '', Knowledge(revision=0)
        return row[0],row[1] or item,Knowledge.model_validate_json(row[2]) if row[2] else Knowledge(revision=0)


class PriceTrial(BaseModel):
    model_config = ConfigDict(extra='forbid',str_strip_whitespace=True)
    question: str = Field(min_length=1,max_length=200)
    prices: list[ai_pricing.Offer] = Field(max_length=100)


def checked_catalog(db,owner,account,item,prices):
    multi,synced = ai_pricing.catalog(db,account,item,owner)
    names = {ai_pricing.key(row['name']) for row in synced}
    if any(row.alias and ai_pricing.key(row.alias) in names for row in prices):
        raise ValueError('简称与已有商品规格重复')
    return multi,synced


def trial_quote(db,owner,account,item,data):
    read(db,account,item,owner)
    ai_pricing.validate(data.prices)
    multi,synced = checked_catalog(db,owner,account,item,data.prices)
    variants = ai_pricing.combine(synced,data.prices)
    result = ai_pricing.quote(variants,ai_memory.clean(data.question),[]) if multi or variants else None
    return {'reply':result}


def save(db,owner,account,item,data):
    with db.lock,db.conn:
        db.conn.execute('BEGIN IMMEDIATE')
        _,_,old = read(db,account,item,owner)
        if data.revision != old.revision:
            raise ValueError('已在其他页面保存，请重新打开后修改')
        # An already-open older admin page does not submit this field.
        prices = data.prices if 'prices' in data.model_fields_set else old.prices
        checked_catalog(db,owner,account,item,prices)
        new = data.model_copy(update={'revision':old.revision+1, 'prices':prices})
        db.conn.execute('INSERT OR REPLACE INTO ai_product_knowledge VALUES (?,?,?,?,?)',
                        (owner,account,item,new.revision,new.model_dump_json()))
        return new.model_dump()


def topics(db,owner,account,item,exclude=''):
    """Aggregate up to 500 visible questions. No raw example or identity reaches the prompt."""
    with db.lock:
        rows = db.conn.execute('''SELECT m.chat_id,substr(m.content,1,300) FROM chat_messages m
            JOIN cookies c ON c.id=m.cookie_id AND c.user_id=?
            WHERE m.cookie_id=? AND m.item_id=? AND m.direction=2 AND m.ai_visible=1
            AND m.content_type IN (0,1) AND m.chat_id NOT IN (?,?)
            AND m.id > COALESCE((SELECT MAX(r.last_id) FROM ai_memory_reset r WHERE
                r.cookie_id=m.cookie_id AND r.chat_id IN ('',replace(m.chat_id,'@goofish',''))),0)
            ORDER BY m.id DESC LIMIT 500''',(owner,account,item,_id(exclude),_id(exclude)+'@goofish')).fetchall()
    counts=defaultdict(set)
    for chat,text in rows:
        if not _known(_id(chat)) or not text or text.startswith('['):
            continue
        for label,pattern in TOPICS.items():
            if pattern.search(text):
                counts[label].add(_id(chat))
    return dict(Counter({k:len(v) for k,v in counts.items()}).most_common())


def stamp(db,account,item):
    owner,_,config = read(db,account,item)
    return (owner,config.revision,bool(owner and db.access.allows(owner,'ai','items')),
            ai_pricing.snapshot(db,account,item))


def context_for(db,account,item,chat,opts):
    owner,_,config = read(db,account,item)
    if owner is None or not db.access.allows(owner,'ai','items'):
        return Knowledge(revision=0), []
    labels=[]
    if opts['enabled'] and opts['summary'] and db.access.allows(owner,'chat'):
        labels=[label for label,n in topics(db,owner,account,item,chat).items() if n>=2][:5]
    return config,labels


def guidance(config,labels):
    lines=[]
    if labels:
        lines.append('本商品常见咨询主题（仅供理解意图，不代表商品具备相应功能）：'+'、'.join(labels))
    if config.answers:
        lines.append('卖家已确认的本商品公开问答。只在问题相符时参考，不把个别买家的承诺推广给其他人。')
        lines.extend(json.dumps(r.model_dump(),ensure_ascii=False) for r in config.answers)
    return '\n'.join(lines)


def direct(config,current,context):
    request=trial_intent(current,context)
    if request and config.trial_url:
        return '试玩链接：'+config.trial_url,'试玩链接'
    for row in config.answers:
        if normalized(current)==normalized(row.question):
            return row.answer,'已确认问答'
    if request:
        return NO_LINK,'试玩待跟进'
    return None,''


def guard(reply,current,context):
    trial = TRIAL.search(current) or TRIAL.search(reply) or any(
        TRIAL.search(row['content']) for row in context[-2:])
    if (PROMISE.search(reply) or reply.startswith('__IMAGE_SEND__')
            or (trial and (LINK.search(reply) or '[已隐藏]' in reply))):
        return NO_INFO
    return reply


def review(db,owner,account,item=None):
    """Local review only. Use adjacent turns, drop ambiguous, cleared and filtered evidence."""
    with db.lock:
        if not db.access.allows(owner,'ai','items','chat'):
            return [],[]
        opts = ai_memory.options(db.get_ai_reply_settings(account).get('memory'))
        if not opts['enabled']:
            return [],[]
        rows = db.conn.execute('''SELECT m.id,m.chat_id,m.sender_id,m.direction,m.reply_source,
            m.item_id,substr(m.content,1,801),m.content_type,m.created_at,m.ai_visible
            FROM chat_messages m JOIN cookies c ON c.id=m.cookie_id
            WHERE m.cookie_id=? AND c.user_id=? AND m.id>COALESCE((
              SELECT MAX(r.last_id) FROM ai_memory_reset r WHERE r.cookie_id=m.cookie_id
              AND r.chat_id IN ('',replace(m.chat_id,'@goofish',''))),0)
            ORDER BY m.id DESC LIMIT 3000''',(account,owner)).fetchall()
        seen = {(p,c):n for p,c,n in db.conn.execute(
            'SELECT item,chat,last_id FROM ai_product_reviewed WHERE owner=? AND account=?',(owner,account))}
    last={}
    asked=set()
    pending={}
    drafts=Counter()
    wording={}
    for rid,cid,sender,direction,source,product,text,kind,created,visible in reversed(rows):
        chat,product=_id(cid),_id(product)
        if not visible or kind not in (0,1) or not text or text.startswith('['):
            last.pop(chat,None)
            continue
        if direction==2:
            buyer=_id(sender)
            if not valid_item(product) and chat in last and last[chat][0][2]==buyer and not _known(product):
                product=last[chat][0][0]
            if not valid_item(product) or not _known(buyer) or not _known(chat):
                last.pop(chat,None)
                continue
            key=(product,chat,buyer)
            last[chat]=(key,text)
            if DECLINE.search(text) or re.fullmatch(r'收到[了啦哈！!。]*',text):
                pending.pop(key,None)
                asked.discard(key)
            elif trial_intent(text,[]):
                asked.add(key)
            elif not nudge(text):
                asked.discard(key)
            continue
        if direction!=1 or chat not in last:
            continue
        key,question=last[chat]
        actual,_,buyer=key
        if product and valid_item(product) and actual!=product:
            last.pop(chat,None)
            continue
        if item and actual!=item:
            continue
        last[chat]=(key,'')
        if source not in ('AI','手动','关键词','指定商品','默认'):
            continue
        if source=='手动' and not opts['manual']:
            continue
        if source not in ('手动','AI') and not opts['rules']:
            continue
        if (key in asked or TRIAL.search(text) or (key in pending and (not question or nudge(question)))) and (
                LINK.search(text) or re.search(r'(?:不提供|没有|不支持)(?:免费)?(?:试玩|试用|体验)',text)):
            pending.pop(key,None)
            asked.discard(key)
        elif source=='AI' and (text==NO_LINK or (PROMISE.search(text) and (key in asked or TRIAL.search(text)))):
            asked.add(key)
            if rid>seen.get((actual,chat),0):
                pending[key]=dict(item=actual,chat=chat,buyer=buyer,id=rid,time=created)
        if (item and opts['summary'] and source=='手动' and 2<=len(question)<=100 and 3<=len(text)<=400
                and not re.search(r'优惠|最低|包邮|元|[￥¥]|订单|收货|发货|给你|给您|专属|亲爱的|便宜|退款|私聊|小刀|底价',question+text)):
            try:
                row=Answer(question=question,answer=text)
            except ValueError:
                continue
            group=(normalized(row.question),normalized(row.answer))
            drafts[group]+=1
            wording[group]=row
    suggestions=[dict(**wording[k].model_dump(),count=n) for k,n in drafts.most_common(40)]
    return sorted(pending.values(),key=lambda p:-p['id']),suggestions


def suggested_url(db,owner,account,item):
    # Only a labelled, unambiguous URL in the seller's own notes can be proposed for review.
    with db.lock:
        row=db.conn.execute("""SELECT i.ai_prompt FROM item_info i JOIN cookies c ON c.id=i.cookie_id
            WHERE c.user_id=? AND c.id=? AND i.item_id=?""",(owner,account,item)).fetchone()
    urls=re.findall(r'(?mi)^\s*(?:公开)?(?:试玩|试用|体验)(?:链接|地址|入口)\s*[:：]\s*(https://[^\s，。]+)\s*$',
                    (row[0] or '')[:4000] if row else '')
    if len(set(urls))==1:
        try:
            return Knowledge(revision=0,trial_url=urls[0]).trial_url
        except ValueError:
            pass
    return ''


def editor(db,owner,account,item):
    _,title,config=read(db,account,item,owner)
    settings=db.get_ai_reply_settings(account)
    opts=ai_memory.options(settings.get('memory'))
    summarize=bool(opts['enabled'] and opts['summary'] and db.access.allows(owner,'chat'))
    todo,drafts=review(db,owner,account,item)
    known={normalized(r.question) for r in config.answers}
    _,synced=ai_pricing.catalog(db,account,item,owner)
    return dict(title=title,config=config.model_dump(),pending=todo,sku_prices=synced,
                topics=topics(db,owner,account,item) if summarize else {},
                drafts=[r for r in drafts if normalized(r['question']) not in known][:8],
                suggestion=suggested_url(db,owner,account,item) if not config.revision else '',
                ai_enabled=bool(settings.get('ai_enabled')),summarize=summarize,manual=opts['manual'])


def followups(db,owner):
    with db.lock:
        accounts=[r[0] for r in db.conn.execute('SELECT id FROM cookies WHERE user_id=?',(owner,))]
    result=[]
    for account in accounts:
        pending,_=review(db,owner,account)
        for job in pending[:100]:
            current,title,cfg=read(db,account,job['item'])
            if current is not None and current!=owner:
                continue
            result.append(dict(**job,account=account,title=title or job['item'],
                               available=bool(title),ready=bool(cfg.trial_url)))
    return sorted(result,key=lambda p:-p['id'])[:100]


def finish(db,owner,account,rid):
    pending,_=review(db,owner,account)
    task=next((job for job in pending if job['id']==rid),None)
    if not task:
        raise ValueError('待办已变化，请刷新后再试')
    with db.lock,db.conn:
        db.conn.execute('''INSERT INTO ai_product_reviewed(owner,account,item,chat,last_id)
            SELECT user_id,id,?,?,? FROM cookies WHERE id=? AND user_id=?
            ON CONFLICT(owner,account,item,chat) DO UPDATE SET last_id=max(last_id,excluded.last_id)''',
            (task['item'],task['chat'],rid,account,owner))
    return {'success':True}
