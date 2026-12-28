"""Synthetic seller review, permissions and browser workflow for item knowledge."""
import json
from pathlib import Path
import secrets
import time
import unittest
from unittest.mock import patch

from fastapi.testclient import TestClient

from support import IsolatedDatabaseMixin
from utils import ai_product as product, ai_memory


class ProductTests(IsolatedDatabaseMixin,unittest.TestCase):
    url='https://example.invalid/trial'
    path='/api/ai-product/config?account=shop&item=A'
    queue='/api/ai-product/followups'

    def setUp(self):
        import reply_server as server
        self.root=Path(__file__).resolve().parents[1]
        db=self.db=self.database_type(str(Path(self.db.db_path).parent/(secrets.token_hex(6)+'.db')))
        self.addCleanup(db.close)
        for path in ['db_manager.db_manager','reply_server.db_manager']:
            self.enterContext(patch(path,db))
        db.create_user('seller','seller@example.invalid',secrets.token_urlsafe(18))
        self.owner=db.get_user_by_username('seller')['id']
        self.other=db.get_user_by_username('admin')['id']
        for name,uid in [('shop',self.owner),('second',self.owner),('outside',self.other)]:
            db.save_cookie(name,'synthetic',user_id=uid)
        for account,item in [('shop','A'),('shop','B'),('second','A'),('outside','A')]:
            db.save_item_info(account,item,{'title':'同名商品'})
        self.enterContext(patch.object(server,'SESSION_TOKENS',{
            name: dict(username=name,user_id=uid,is_admin=name=='admin',timestamp=time.time())
            for name,uid in [('seller',self.owner),('admin',self.other)]}))
        self.client=TestClient(server.app,headers={'Authorization':'Bearer seller'})
        self.addCleanup(self.client.close)

    def add(self,text,source='',chat='chat',item='A',visible=True):
        return self.db.save_chat_message('shop',chat,'seller' if source else 'buyer','demo',text,
            item_id=item,direction=1 if source else 2,reply_source=source or None,ai_visible=visible)

    def test_intent_and_no_false_promise(self):
        for text in ['能先试玩下吗','有试玩链接吗','有试用吗','试玩','想体验一下','有demo吗','可以试试看吗','试用地址发我']:
            self.assertTrue(product.trial_intent(text,[]),text)
        context=[dict(role='user',content='试玩链接发我'),dict(role='assistant',content='我去找一下试玩链接')]
        for text in ['找到了吗','链接呢','发我一下','怎么还没发','好的，发给我','找好了吗']:
            self.assertTrue(product.trial_intent(text,context),text)
        for text in ['支持试玩版吗','试玩版支持什么系统','试玩需要付费吗','试玩可以玩多久',
                     '别发试玩链接','不用了','不需要试玩','谢谢','好的','链接打不开','试玩过了',
                     '试玩版和正式版的区别吗','发票在哪','不想试玩','试玩安全吗','给我'*1500]:
            self.assertFalse(product.trial_intent(text,context),text)
        self.assertFalse(product.trial_intent('链接呢',[]))
        self.assertFalse(product.trial_intent('链接呢',context+[dict(role='user',content='不要了')]))
        self.assertFalse(product.trial_intent('链接呢',context+[dict(role='assistant',content='试玩链接：[已隐藏]')]))

    def test_drafts_require_adjacent_manual_review_and_settings(self):
        for chat in ('first','another'):
            self.add('可以联机吗？',chat=chat)
            self.add('支持双人联机','手动',chat,None)
        for bad in ('发我手机号','这是唯一优惠','到手50元','我帮你查查','加我微信','试试 '+self.url,'13812345678'):
            self.add('怎么安装')
            self.add(bad,'手动',item=None)
        self.add('支持中文吗')
        self.add('自动生成','AI')
        self.add('自动后补充','手动')
        self.add('可以装吗')
        self.add('其他商品','手动',item='B')
        self.add('怎么启动')
        self.add('过滤',visible=False)
        self.add('禁止使用','手动')
        state=self.client.get(self.path).json()
        self.assertEqual(state['drafts'],[dict(question='可以联机吗？',answer='支持双人联机',count=2)])
        self.assertEqual(state['config']['answers'],[])
        self.assertEqual(state['topics']['联机与多人玩法'],2)
        ai_memory.reset(self.db,'shop','first')
        self.assertEqual(self.client.get(self.path).json()['drafts'][0]['count'],1)
        for option in ['manual','summary','enabled']:
            self.db.save_ai_reply_settings('shop',dict(ai_enabled=True,memory={option:False}))
            result=self.client.get(self.path).json()
            self.assertEqual(result['drafts'],[])
            if option!='manual':
                self.assertFalse(result['topics'])

    def test_ownership_revision_prompt_and_permissions(self):
        self.db.update_item_detail('shop','A','公开说明','试玩链接：'+self.url)
        self.assertEqual(self.client.get(self.path).json()['suggestion'],self.url)
        self.assertFalse(product.read(self.db,'shop','A')[2].trial_url)
        cfg=dict(revision=0,trial_url=self.url,answers=[dict(question='试用多久',answer='免费三天')])
        self.assertEqual(self.client.put(self.path,json=cfg).status_code,200)
        self.assertEqual(self.client.put(self.path,json=cfg).status_code,400)
        self.assertEqual(self.client.get(self.path).json()['config']['revision'],1)
        for account,item in [('shop','B'),('outside','A'),('second','A'),('shop','unknown')]:
            self.assertFalse(product.read(self.db,account,item)[2].answers)
        self.assertEqual(self.client.get(self.path.replace('shop','outside')).status_code,403)
        self.assertEqual(self.client.get(self.path,headers={'Authorization':''}).status_code,401)
        self.assertEqual(self.client.get(self.path.replace('item=A','item=absent')).status_code,400)
        self.add('有试玩链接吗')
        self.add(product.NO_LINK,'AI')
        for key in ('chat','items','ai'):
            with self.db.conn:
                self.db.conn.execute('UPDATE user_permissions SET overrides=? WHERE user_id=?',
                    (json.dumps({key:False}),self.owner))
            self.assertEqual(self.client.get(self.queue).status_code,403)
            response=self.client.get(self.path)
            if key=='chat':
                self.assertEqual(response.json()['pending'],[])
                self.assertEqual(response.json()['topics'],{})
            else:
                self.assertEqual(response.status_code,403)
                self.assertEqual(self.client.put(self.path,json=cfg).status_code,403)
                self.assertFalse(product.context_for(self.db,'shop','A','c',ai_memory.options())[0].answers)
        with self.db.conn:
            self.db.conn.execute('UPDATE cookies SET user_id=? WHERE id=?',(self.other,'shop'))
        self.assertFalse(self.db.conn.execute('SELECT * FROM ai_product_knowledge').fetchall())
        self.assertFalse(product.followups(self.db,self.other))

    def test_backup_preserves_owner_knowledge(self):
        before=self.db.export_backup(self.owner)
        cfg=product.Knowledge(revision=0,trial_url=self.url)
        product.save(self.db,self.owner,'shop','A',cfg)
        self.assertNotIn('ai_product_knowledge',self.db.export_backup(self.owner)['data'])
        full=self.db.export_backup()
        self.assertTrue(full['data']['ai_product_knowledge']['rows'])
        self.assertTrue(self.db.import_backup(before,self.owner))
        self.assertEqual(product.read(self.db,'shop','A')[2].trial_url,self.url)
        with self.db.conn:
            self.db.conn.execute('DELETE FROM ai_product_knowledge')
        self.assertTrue(self.db.import_backup(full))
        self.assertEqual(product.read(self.db,'shop','A')[2].trial_url,self.url)

    def test_price_preview_does_not_save_and_revision_protects_legacy_page(self):
        from utils import sku_delivery as sku
        sku.remember(self.db,'shop','A',[[dict(name='类型',value=x)] for x in ('初级','初级+进阶')])
        query=self.path.replace('config','quote')
        offers=[dict(name='初级',price='89'),dict(name='初级+进阶',price='189.50',alias='进阶')]
        payload=dict(prices=offers,question='89是进阶的价格吗')
        before=self.db.conn.total_changes
        reply=self.client.post(query,json=payload)
        self.assertEqual(reply.json()['reply'],'89 元对应初级，初级+进阶是 189.5 元。')
        self.assertEqual(before,self.db.conn.total_changes)
        self.assertEqual(self.client.get(self.path).json()['config']['prices'],[])
        self.assertEqual(self.client.post(query.replace('shop','outside'),json=payload).status_code,403)
        self.assertEqual(self.client.post(query,json=payload,headers={'Authorization':''}).status_code,401)
        config=dict(prices=offers,revision=0)
        self.assertEqual(self.client.put(self.path,json=config).status_code,200)
        self.assertEqual(self.client.put(self.path,json=config).status_code,400)
        self.assertEqual(len(self.client.put(self.path,json=dict(revision=1)).json()['prices']),2)
        self.assertEqual(self.client.get(self.path.replace('shop','second')).json()['config']['prices'],[])
        self.assertFalse(self.client.get(self.path.replace('item=A','item=B')).json()['sku_prices'])
        for bad in ('NaN','-1','1.099','1e5','0.',''):
            config=dict(revision=2,prices=[dict(name='初级',price=bad)])
            self.assertEqual(self.client.put(self.path,json=config).status_code,422)
        config=dict(revision=2,prices=[dict(name='初级',price='129',alias='初级+进阶')])
        self.assertEqual(self.client.put(self.path,json=config).status_code,400)
        with self.db.conn:
            self.db.conn.execute('UPDATE user_permissions SET overrides=? WHERE user_id=?',
                                 (json.dumps({'items':False}),self.owner))
        self.assertEqual(self.client.post(query,json=payload).status_code,403)

    def test_cached_variant_quotes_preserve_scope_and_precedence(self):
        from utils import ai_pricing as price, sku_delivery as sku
        cached = [dict(spec_name='版本', spec_value=name, price=value)
                  for name, value in [('内购', '188.00'), ('后台', '388.00')]]
        cached.append(dict(spec_name='版本', spec_value='历史', source='orders', price='1'))
        self.assertTrue(self.db.update_item_sku_specs('shop', 'A', cached))
        query = self.path.replace('config', 'quote')
        def ask(question, prices=None):
            return self.client.post(query, json=dict(prices=prices or [], question=question)).json()['reply']
        self.assertEqual(ask('后台多少钱'), '后台 388 元。')
        self.assertEqual(ask('188是后台价格吗'), '188 元对应内购，后台是 388 元。')
        self.assertEqual(ask('后台多少钱', [dict(name='后台', price='398')]), '后台 398 元。')
        self.assertEqual(len(price.catalog(self.db, 'shop', 'A')[1]), 2)
        self.assertFalse(price.catalog(self.db, 'second', 'A')[1])
        self.assertFalse(price.catalog(self.db, 'shop', 'A', self.other)[1])
        prior = product.stamp(self.db, 'shop', 'A')
        cached[1]['price'] = '368.00'
        self.db.update_item_sku_specs('shop', 'A', cached)
        self.assertNotEqual(prior, product.stamp(self.db, 'shop', 'A'))
        self.assertEqual(ask('后台多少钱'), '后台 368 元。')
        sku.remember(self.db, 'shop', 'A', [([dict(name='版本', value='后台')], '418')], priced=True)
        self.assertEqual(ask('后台多少钱'), '后台 418 元。')

    def test_catalog_price_fields_scope_conflicts_and_backup(self):
        from utils import ai_pricing as price, sku_delivery as sku
        details={'data':{'itemId':'A','skuInfo':{'skuList':[
            {'properties':[{'name':'套餐','value':'月版'}],'priceInCent':'2990'},
            {'properties':[{'name':'套餐','value':'年版'}],'priceInCent':'19900'},
            {'properties':[{'name':'套餐','value':'年版'}],'priceInCent':'12900'},
            {'properties':[{'name':'套餐','value':'季版'}],'price':'7990'}]}}}
        self.assertEqual(sku.collect_payload(details,'B',priced=True),[])
        rows=sku.collect_payload(details,'A',priced=True)
        sku.remember(self.db,'shop','A',rows,priced=True)
        expected=[dict(name='月版',price='29.9'),dict(name='年版',price=''),dict(name='季版',price='')]
        self.assertEqual(price.catalog(self.db,'shop','A'),(True,expected))
        self.assertEqual(self.client.get(self.path).json()['sku_prices'],expected)
        old=self.db.export_backup(self.owner)
        self.assertTrue(self.db.import_backup(old,self.owner))
        self.assertEqual(price.catalog(self.db,'shop','A')[1],expected)
        with self.db.conn:
            self.db.conn.execute("UPDATE cookies SET user_id=? WHERE id='shop'",(self.other,))
        self.assertEqual(price.catalog(self.db,'shop','A')[1],[])
        cfg={'sku_config':{'properties':[{'name':'颜色'},{'name':'型号'}],
             'items':[dict(values=['浅蓝','小号'],price='29.95')]}}
        self.assertEqual(sku.collect_payload(cfg,'A',trusted=True,priced=True)[0][1],'29.95')

    def test_price_followup_ambiguity_and_non_price_questions(self):
        from utils import ai_pricing as price
        rows=[price.Variant('基础','129'),price.Variant('基础+管理','359')]
        for question in ('管理多少钱','带管理的怎么卖','管理要多少','管理价格','基础+管理什么价','管理是359吗'):
            self.assertEqual(price.quote(rows,question,[]),'基础+管理 359 元。',question)
        for question in ('129是管理的价格吗','管理是129吗','129包括管理吗','129可以开管理吗'):
            self.assertEqual(price.quote(rows,question,[]),'129 元对应基础，基础+管理是 359 元。',question)
        for question in ('怎么安装','管理怎么开启','管理能用30天吗','管理支持安卓13吗','管理能开2个吗','支持多少人','可以试用吗'):
            self.assertIsNone(price.quote(rows,question,[]),question)
        self.assertEqual(price.quote(rows,'管理呢',[dict(role='user',content='基础怎么卖')]),'基础+管理 359 元。')
        self.assertEqual(price.quote(rows,'多少钱',[dict(role='user',content='【其他商品】基础')]),'基础 129 元，基础+管理 359 元。')
        self.assertEqual(price.quote(rows,'基础多少钱',[]),'基础 129 元。')
        self.assertEqual(price.quote(rows,'多少钱',[]),'基础 129 元，基础+管理 359 元。')
        self.assertEqual(price.quote(rows,'129是哪个版本',[]),'基础 129 元。')
        self.assertEqual(price.quote(rows,'不要管理的多少钱',[]),'基础 129 元，基础+管理 359 元。')
        history=[dict(role='user',content='129是管理价吗'),dict(role='assistant',content='对的')]
        self.assertEqual(price.quote(rows,'你确定吗？',history),'129 元对应基础，基础+管理是 359 元。')
        self.assertEqual(price.quote(rows,'129吗',history),'129 元对应基础，基础+管理是 359 元。')
        history.extend([dict(role='user',content='你确定吗'),dict(role='assistant',content='是的')])
        self.assertEqual(price.quote(rows,'那基础呢',history),'基础 129 元。')
        self.assertEqual(price.quote(rows,'基础加管理多少钱',[]),'基础+管理 359 元。')
        rows.append(price.Variant('增强+管理','499'))
        self.assertEqual(price.quote(rows,'管理多少钱',[]),'基础+管理 359 元，增强+管理 499 元。')
        self.assertEqual(price.quote(rows,'基础多少钱',[]),'基础 129 元。')

    def test_validation(self):
        for url in ('http://example.invalid','https://u:p@example.invalid','https://example.invalid/?token=x',
                    'https://example.invalid/?%74oken=x','https://example.invalid/ a','https://localhost'):
            with self.assertRaises(ValueError):
                product.Knowledge(revision=0,trial_url=url)
        for text in ('手机号','含有 https://example.invalid','稍后发给你','__IMAGE_SEND__','验证码 1234'):
            with self.assertRaises(ValueError):
                product.Answer(question='请问如何下载',answer=text)
        with self.assertRaises(ValueError):
            product.Knowledge(revision=0,answers=[dict(question=q,answer='支持联机') for q in ['联机吗','联机吗？']])

    def test_manual_resolution_cancellation_and_new_requests(self):
        self.add('能试玩一下吗')
        self.add('等等，这个我需要看一看','AI',item=None)
        self.assertEqual(len(self.client.get(self.queue).json()),1)
        self.add('试玩链接：'+self.url,'手动',item=None)
        self.assertEqual(self.client.get(self.queue).json(),[])
        self.add('有试玩链接吗')
        mid=self.add(product.NO_LINK,'AI')
        path='/api/ai-product/finish?account=shop&message_id='+str(mid)
        self.assertEqual(self.client.post(path).status_code,200)
        self.assertEqual(self.client.get(self.queue).json(),[])
        self.assertEqual(self.client.post(path).status_code,400)
        self.add('试玩版呢')
        self.add(product.NO_LINK,'AI')
        self.add('不用了',item='B')
        self.assertEqual(len(self.client.get(self.queue).json()),1)
        self.add('不用发了')
        self.assertFalse(self.client.get(self.queue).json())

    def test_browser_seller_review_save_queue_and_prefill(self):
        self.add('可以联机吗')
        self.add('支持双人联机','手动',item=None)
        self.add('试玩链接有吗')
        self.add('我去找一下','AI')
        from utils import sku_delivery as sku
        sku.remember(self.db,'shop','A',[[dict(name='套餐',value=v)] for v in ('单机','单机+联机')])
        from playwright.sync_api import sync_playwright
        from urllib.parse import urlsplit
        errors=[]
        def route(r):
            req=r.request
            url=urlsplit(req.url)
            p=url.path
            if url.netloc!='demo.test':
                return r.abort()
            if p=='/admin':
                from utils.static_assets import inject_admin_asset_versions
                static=self.root/'static'
                html=inject_admin_asset_versions((static/'index.html').read_text(encoding='utf8'),static)
                return r.fulfill(content_type='text/html',body=html)
            if p.startswith(('/static/','/api/ai-product/')) or p in ('/verify','/registration-status','/api/login-captcha-enabled'):
                resp=self.client.request(req.method,p+('?' +url.query if url.query else ''),
                    headers={'Authorization':req.headers.get('authorization',''),'Content-Type':'application/json'},content=req.post_data)
                if p.startswith('/api/ai-product/') and resp.status_code>=400:
                    errors.append((p,resp.status_code))
                return r.fulfill(status=resp.status_code,body=resp.content,content_type=resp.headers.get('content-type','text/plain'))
            if p.startswith(('/cookies','/items','/delivery-rules','/delivery-logs','/accounts')):
                return r.fulfill(json=[])
            if p=='/api/chat/send':
                errors.append('unexpected send')
            return r.fulfill(json={'success':True,'data':[],'accounts':[dict(id='shop')],'sessions':[],'messages':[]})

        with sync_playwright() as pw:
            if not Path(pw.chromium.executable_path).is_file():
                self.skipTest('Chromium not installed')
            browser=pw.chromium.launch(headless=True,args=['--no-sandbox'])
            page=browser.new_page(viewport={'width':1360,'height':900})
            page.set_default_timeout(4500)
            page.route('**/*',route)
            page.on('dialog',lambda d:d.accept())
            page.on('pageerror',lambda e:errors.append(str(e)[:90]))
            page.add_init_script("localStorage.setItem('auth_token','seller')")
            page.goto('http://demo.test/admin',wait_until='domcontentloaded')
            page.wait_for_function('window.aiProduct && aiProduct.allowed()')
            page.evaluate("showToast=()=>{}; initChatSSE=()=>{}; showSection('items')")
            page.wait_for_timeout(250)
            page.evaluate("""filteredItemsData=[{cookie_id:'shop',item_id:'A',item_title:'同名商品'}];
                currentItemsPage=1; displayCurrentPageItems()""")
            page.click('[data-product-item="A"]')
            page.fill('#trialUrl',self.url)
            entries=page.locator('#skuOffers > div')
            entries.nth(0).get_by_label('AI 报价（元）').fill('129')
            entries.nth(1).get_by_label('AI 报价（元）').fill('359')
            entries.nth(1).get_by_label('简称').fill('联机')
            page.fill('#priceQuery','129是联机价吗')
            page.click('#tryPrice')
            page.locator('#pricePreview').filter(has_text='129 元对应单机，单机+联机是 359 元。').wait_for()
            page.click('#draftList button')
            self.assertEqual(page.input_value('#approvedAnswers textarea'),'支持双人联机')
            for width in (1360,375):
                page.set_viewport_size({'width':width,'height':820})
                page.wait_for_timeout(200)
                self.assertTrue(page.locator('#productKnowledge .modal-body').evaluate(
                    'n=>n.scrollWidth<=n.clientWidth+1'))
                self.assertTrue(page.locator('#knowledgeSave').evaluate(
                    'n=>n.getBoundingClientRect().right<=innerWidth+1 && n.getBoundingClientRect().bottom<=innerHeight+1'))
            page.click('#knowledgeSave')
            page.get_by_text('已保存，下次 AI 回复生效').wait_for()
            page.click('#trialPending')
            page.locator('#trialList').get_by_text('已有链接',exact=False).wait_for()
            page.locator('#trialList').get_by_text('商品经验',exact=True).click()
            page.wait_for_selector('#approvedAnswers input')
            self.assertEqual(page.input_value('#trialUrl'),self.url)
            self.assertEqual(entries.nth(1).get_by_label('AI 报价（元）').input_value(),'359')
            self.assertTrue(page.is_hidden('#answerSuggestions'))
            page.click('#knowledgeBack')
            page.evaluate("chatInputBox.value='草稿'")
            page.get_by_text('去补发',exact=True).click()
            self.assertEqual(page.input_value('#chatInputBox'),'草稿')
            page.evaluate("chatInputBox.value=''")
            page.set_viewport_size({'width':1360,'height':880})
            page.get_by_text('去补发',exact=True).click()
            page.wait_for_function("()=>document.querySelector('#chatInputBox').value.startsWith('试玩链接')")
            self.assertEqual(page.input_value('#chatInputBox'),'试玩链接：'+self.url)
            self.assertEqual(page.evaluate('[chatCurrentCookieId,chatCurrentChatId,chatCurrentToUserId,chatCurrentItemId]'),
                             ['shop','chat','buyer','A'])
            page.evaluate("selectChatSession({chat_id:'different',buyer_id:'buyer2',item_id:'B'})")
            self.assertEqual(page.input_value('#chatInputBox'),'')
            self.assertEqual(errors,[])
            browser.close()
