"""Strict SKU selection and inventory checks. Only temporary orders and simulated transports."""
import asyncio
import json
from pathlib import Path
import secrets
import time
import unittest
from unittest.mock import AsyncMock, patch

from fastapi.testclient import TestClient

from support import IsolatedDatabaseMixin
from utils import sku_delivery as sku


def mapping(value, card_id, **opts):
    return sku.Mapping(specs=sku.pairs('套餐类型',value),card_id=card_id,**opts)


class SkuDeliveryTests(IsolatedDatabaseMixin,unittest.TestCase):
    def setUp(self):
        import reply_server as server
        import XianyuAutoAsync as x
        self.root=Path(__file__).resolve().parents[1]
        db=self.db=self.database_type(str(Path(self.db.db_path).parent/(secrets.token_hex(6)+'.db')))
        self.addCleanup(db.close)
        for path in ['db_manager.db_manager','reply_server.db_manager','XianyuAutoAsync.db_manager']:
            self.enterContext(patch(path,db))
        db.create_user('seller','seller@example.invalid',secrets.token_urlsafe(18))
        self.owner=db.get_user_by_username('seller')['id']
        self.other=db.get_user_by_username('admin')['id']
        self.scope=self.owner,'shop','A'
        for name,uid in [('shop',self.owner),('second',self.owner),('outside',self.other)]:
            db.save_cookie(name,'synthetic',user_id=uid)
        raw={'title':'同名商品','itemSkuList':[
            {'propertyList':[{'propertyText':'套餐类型','valueText':v}]} for v in ('月卡','年卡')]}
        for acc,item in [('shop','A'),('shop','B'),('second','A'),('outside','A')]:
            db.save_item_info(acc,item,raw)
        self.cards=[db.create_card(name=v,card_type='data',data_content=f'synthetic-{i}\nreserve-{i}',user_id=self.owner)
                    for i,v in enumerate(['月卡库存','年卡库存'])]
        self.other_card=db.create_card(name='other',card_type='text',text_content='other-secret',user_id=self.other)
        self.old=db.create_card(name='旧规则',card_type='text',text_content='legacy',user_id=self.owner)
        db.create_delivery_rule(keyword='同名商品',card_id=self.old,user_id=self.owner)
        self.cfg=sku.Config(active=True,version=0,rows=[mapping(v,c) for v,c in zip(('月卡','年卡'),self.cards)])
        self.enterContext(patch.object(server,'SESSION_TOKENS',{
            name: dict(username=name,user_id=uid,is_admin=name=='admin',timestamp=time.time())
            for name,uid in [('seller',self.owner),('admin',self.other)]}))
        self.client=TestClient(server.app,headers={'Authorization':'Bearer seller'})
        self.addCleanup(self.client.close)
        self.path='/api/sku-delivery/config?account=shop&item=A'
        live=self.live=x.XianyuLive.__new__(x.XianyuLive)
        live.cookie_id,live.user_id,live.myid='shop',self.owner,'seller'
        live._safe_str=str
        live.order_status_handler=None
        live.fetch_item_detail_from_api=AsyncMock(return_value='')
        live.send_msg=AsyncMock()
        live._fetch_api_card_result=AsyncMock()

    def run_order(self,value,*,item='A',mode='auto',fields=None,order=None):
        details={'spec_name':'套餐类型','spec_value':value} if value else {}
        details.update(fields or {})
        self.live.fetch_order_detail_info=AsyncMock(return_value=details)
        return asyncio.run(self.live._auto_delivery(
            item_id=item,item_title='同名商品',order_id=order or secrets.token_hex(8),send_user_id='buyer',
            include_meta=True,delivery_trigger=mode))

    def test_exact_batch_and_independent_scope(self):
        sku.save(self.db,self.scope,self.cfg)
        for n,value in enumerate(['月卡','年卡']):
            result=self.run_order(value)
            self.assertEqual(result['match_mode'],'sku_exact',result)
            self.assertEqual(result['card_id'],self.cards[n])
            self.assertEqual(result['data_line'],f'synthetic-{n}')
            self.assertTrue(result['data_card_pending_consume'])
        self.assertEqual(self.run_order('年卡',item='B')['content'],'legacy')
        self.live.cookie_id='second'
        self.assertEqual(self.run_order('年卡')['content'],'legacy')
        self.live.send_msg.assert_not_called()

    def test_no_legacy_fallback_partial_unknown_or_missing(self):
        sku.save(self.db,self.scope,self.cfg)
        for value,fields in [('季卡',{}),('月卡',{'spec_name_2':'地区'}),('月卡',{'item_id':'B'}),('',{})]:
            r=self.run_order(value,fields=fields)
            self.assertFalse(r['success'],r)
            self.assertEqual(r['error_code'],'SKU_BLOCKED')
        self.assertEqual(self.db.conn.execute('SELECT count(*) FROM data_card_reservations').fetchone()[0],0)
        self.assertEqual(len(sku.editor(self.db,self.scope)['alerts']),4)

    def test_wrong_input_product_and_case_sensitive_sku(self):
        cfg=sku.Config(active=True,version=0,rows=[mapping('Pro',self.cards[0]),mapping('PRO',self.cards[1])])
        sku.save(self.db,self.scope,cfg)
        result=self.run_order('Pro',item='B',fields={'item_id':'A'})
        self.assertEqual(result['error_code'],'SKU_BLOCKED')
        self.assertEqual(self.run_order('pro')['error_code'],'SKU_BLOCKED')
        self.assertEqual(self.run_order(' PRO ')['card_id'],self.cards[1])

    def test_two_dimensions_reversed_and_manual_trigger(self):
        row=sku.Mapping(specs=sku.pairs('套餐类型','月卡','版本','旗舰版'),card_id=self.cards[0],trigger='manual_only')
        sku.save(self.db,self.scope,sku.Config(active=True,version=0,rows=[row]))
        fields=dict(spec_name='版本',spec_name_2='套餐类型',spec_value_2='月卡')
        self.assertFalse(self.run_order('月卡')['success'])
        self.assertEqual(self.run_order('旗舰版',fields=fields)['match_mode'],'deferred_manual_only')
        self.assertFalse(self.run_order('旗舰版',fields=fields,mode='external')['success'])
        self.assertEqual(self.run_order('旗舰版',fields=fields,mode='manual')['card_id'],self.cards[0])

    def test_disabled_deleted_empty_and_card_spec_conflicts(self):
        db=self.db
        sku.save(db,self.scope,self.cfg)
        db.update_card(self.cards[0],enabled=False,user_id=self.owner)
        db.update_card(self.cards[1],data_content='',user_id=self.owner)
        for v in ['月卡','年卡']:
            self.assertFalse(self.run_order(v)['success'])
        db.delete_card(self.cards[0],user_id=self.owner)
        self.assertFalse(self.run_order('月卡')['success'])
        conflict=db.create_card(name='冲突',card_type='text',text_content='secret',is_multi_spec=True,
                                spec_name='版本',spec_value='普通',user_id=self.owner)
        with self.assertRaises(ValueError):
            sku.save(db,self.scope,sku.Config(active=True,version=1,rows=[mapping('月卡',conflict)]))

    def test_permissions_and_side_effect_free_trial(self):
        client=self.client
        snapshot=client.get(self.path)
        self.assertEqual(snapshot.status_code,200,snapshot.text)
        self.assertNotIn('synthetic-',snapshot.text)
        self.assertNotIn('other-secret',snapshot.text)
        self.assertEqual(len(snapshot.json()['suggestions']),2)
        trial=dict(config=self.cfg.model_dump(),specs=[dict(name='套餐类型',value='月卡')])
        path=self.path.replace('config','simulate')
        before=self.db.conn.total_changes
        result=client.post(path,json=trial)
        self.assertEqual(result.status_code,200,result.text)
        self.assertEqual(result.json()['card']['id'],self.cards[0])
        self.assertNotIn('synthetic-',result.text)
        trial['specs']=[]
        self.assertFalse(client.post(path,json=trial).json()['ok'])
        self.assertEqual(self.db.conn.total_changes,before)
        self.live._fetch_api_card_result.assert_not_called()
        self.assertEqual(client.get(self.path,headers={'Authorization':'Bearer admin'}).status_code,403)
        self.assertEqual(client.get(self.path.replace('shop','outside')).status_code,403)
        self.assertEqual(client.get(self.path,headers={'Authorization':''}).status_code,401)
        bad=self.cfg.model_dump()
        bad['rows'][0]['card_id']=self.other_card
        self.assertEqual(client.put(self.path,json=bad).status_code,400)
        self.assertEqual(sku.load(self.db,self.scope).version,0)
        bad['rows']*=2
        self.assertEqual(client.put(self.path,json=bad).status_code,422)
        for perm in ('items','cards','delivery'):
            with self.db.conn:
                self.db.conn.execute('UPDATE user_permissions SET overrides=? WHERE user_id=?',
                                     (json.dumps({perm:False}),self.owner))
            self.assertEqual(client.get(self.path).status_code,403)
            self.assertEqual(client.put(self.path,json=self.cfg.model_dump()).status_code,403)
            self.assertEqual(client.post(path,json=trial).status_code,403)

    def test_toggle_legacy_lock_optimistic_save_and_transfer(self):
        result=self.client.put(self.path,json=self.cfg.model_dump())
        self.assertEqual(result.status_code,200,result.text)
        self.assertTrue(self.db.get_item_multi_spec_status('shop','A'))
        self.assertEqual(self.client.put('/items/shop/A/multi-spec',json={'is_multi_spec':False}).status_code,409)
        self.assertEqual(self.client.put(self.path,json=self.cfg.model_dump()).status_code,400)
        off=sku.save(self.db,self.scope,sku.Config(active=False,version=1,rows=self.cfg.rows))
        self.assertEqual(self.run_order('月卡')['content'],'legacy')
        with self.db.conn:
            self.db.conn.execute('UPDATE cookies SET user_id=? WHERE id=?',(self.other,'shop'))
        self.assertFalse(sku.load(self.db,self.scope).rows)

    def test_catalog_sync_and_downgrade_during_delay(self):
        items=[dict(id='B',title='同名商品',itemSkuList=[dict(propertyList=[
            dict(propertyText='期限',valueText='一年')])])]
        asyncio.run(self.live.save_items_list_to_db(items,fetch_item_details=False))
        rows=sku.editor(self.db,(self.owner,'shop','B'))['suggestions']
        self.assertTrue(any(r['specs'][0]['value']=='一年' for r in rows))
        cfg=sku.save(self.db,self.scope,self.cfg)
        self.db.update_card(self.cards[0],delay_seconds=2,user_id=self.owner)

        async def edited(*_):
            sku.save(self.db,self.scope,sku.Config(active=False,version=cfg.version,rows=cfg.rows))
        with patch('asyncio.sleep',new=edited):
            result=self.run_order('月卡')
        self.assertEqual(result['error_code'],'SKU_BLOCKED')
        self.assertEqual(self.db.conn.execute('SELECT count(*) FROM data_card_reservations').fetchone()[0],0)

    def test_backup_preserves_bindings_without_user_importing_card_ids(self):
        db=self.db
        original=db.export_backup(self.owner)
        cfg=sku.save(db,self.scope,self.cfg)
        sku.check_stock(db)
        personal=db.export_backup(self.owner)
        self.assertNotIn('sku_delivery',personal['data'])
        full=db.export_backup()
        self.assertTrue(full['data']['sku_delivery']['rows'])
        self.assertTrue(full['data']['sku_alerts']['rows'])
        personal['data']['sku_delivery']=full['data']['sku_delivery']
        self.assertFalse(db.import_backup(personal,self.owner))
        self.assertTrue(db.import_backup(original,self.owner))
        self.assertEqual(sku.load(db,self.scope),cfg)
        self.assertTrue(db.get_item_multi_spec_status('shop','A'))
        with db.conn:
            db.conn.execute('DELETE FROM sku_delivery')
        self.assertTrue(db.import_backup(full))
        self.assertEqual(sku.load(db,self.scope),cfg)
        self.assertEqual(len(sku.editor(db,self.scope)['alerts']),2)

    def test_alerts_dedup_and_rearm(self):
        db=self.db
        sku.save(db,self.scope,self.cfg)
        with patch.object(db,'get_account_notifications',return_value=[dict(enabled=True)]), \
             patch.object(sku,'dispatch_account_notifications',new=AsyncMock(return_value=True)) as sender:
            for _ in range(2):
                sku.check_stock(db)
                asyncio.run(sku.send_pending(db))
            self.assertEqual(sender.await_count,2)
            self.assertNotIn('synthetic-',str(sender.call_args_list))
            db.update_card(self.cards[0],data_content='a\nb\nc\nd',user_id=self.owner)
            sku.check_stock(db)
            self.assertEqual(len(sku.editor(db,self.scope)['alerts']),1)
            db.update_card(self.cards[0],data_content='a\nb',user_id=self.owner)
            sku.check_stock(db)
            asyncio.run(sku.send_pending(db))
            self.assertEqual(sender.await_count,3)
            self.run_order('未配置',order='mock-order')
            self.run_order('未配置',order='mock-order')
            asyncio.run(sku.send_pending(db))
            self.assertEqual(sender.await_count,4)
            self.assertIn('拦截',sender.call_args.args[1])

    def test_catalog_published_and_platform_sources_and_relist(self):
        config={'properties':[{'name':'期限'}],'items':[{'values':['半年']},{'values':['一年']}]}
        self.assertEqual(len(sku.collect_payload({'sku_config':config},'A',trusted=True)),2)
        response=AsyncMock()
        response.url='https://h5.m.goofish.com/item/detail'
        response.status=200
        response.headers={}
        response.text.return_value=json.dumps({'data':{'itemId':'A','itemSkuList':[
            {'propertyList':[dict(propertyText='套餐',valueText='半年')]}]}})
        self.assertEqual(asyncio.run(sku.capture_response(response,'B')),[])
        rows=asyncio.run(sku.capture_response(response,'A'))
        self.assertEqual(rows,[[dict(name='套餐',value='半年')]])
        nested = {'data':{'itemDO':{'itemId':'A'},'skuInfo':{'skuList':[{'properties':rows[0]}]}}}
        self.assertEqual(sku.collect_payload(nested,'A'),rows)
        self.assertFalse(sku.collect_payload(nested,'B'))
        sku.remember(self.db,'shop','A',rows)
        self.assertEqual(len(sku.editor(self.db,self.scope)['suggestions']),3)
        sku.save(self.db,self.scope,self.cfg)
        with self.db.conn:
            sku.relist(self.db.conn,self.owner,'shop','A','B')
        self.assertTrue(sku.active(self.db,(self.owner,'shop','B')))
        self.assertEqual(self.run_order('年卡',item='B')['card_id'],self.cards[1])

    def test_browser_map_save_simulate_and_reopen(self):
        from playwright.sync_api import sync_playwright
        from urllib.parse import urlsplit
        import os
        import base64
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
            if p.startswith('/static/') or p in ('/verify','/registration-status','/api/login-captcha-enabled') or p.startswith(('/api/sku-delivery/', '/delivery-rules', '/cards')):
                resp=self.client.request(req.method,p+('?' +url.query if url.query else ''),
                    headers={'Authorization':req.headers.get('authorization',''),'Content-Type':'application/json'},content=req.post_data)
                if p.startswith('/api/sku-delivery/') and resp.status_code>=400:
                    errors.append((p,resp.status_code))
                return r.fulfill(status=resp.status_code,body=resp.content,content_type=resp.headers.get('content-type','text/plain'))
            if p.startswith(('/cookies','/delivery-rules','/delivery-logs','/accounts')):
                return r.fulfill(json=[])
            return r.fulfill(json={'success':True,'data':[]})

        with sync_playwright() as pw:
            if not Path(pw.chromium.executable_path).is_file():
                self.skipTest('Chromium not installed')
            b=pw.chromium.launch(headless=True,args=['--no-sandbox'])
            page=b.new_page(viewport={'width':1360,'height':900})
            page.set_default_timeout(5000)
            page.route('**/*',route)
            page.on('dialog',lambda d:d.accept())
            page.on('pageerror',lambda e:errors.append(str(e)[:90]))
            page.add_init_script("localStorage.setItem('auth_token','seller')")
            page.goto('http://demo.test/admin',wait_until='domcontentloaded')
            page.wait_for_function('window.skuDeliveryUI && window.skuDeliveryUI.allowed()')
            page.evaluate("showToast=()=>{}; showSection('auto-delivery')")
            page.evaluate("showAddDeliveryRuleModal()")
            page.wait_for_selector('#ruleTriggerMode')
            self.assertEqual(page.input_value('#ruleTriggerMode'),'auto')
            page.select_option('#ruleTriggerMode','after_receipt')
            self.assertIn('无需物流',page.inner_text('#ruleTriggerModeHint'))
            page.fill('#productKeyword','收货测试商品')
            page.select_option('#selectedCard',str(self.cards[0]))
            page.check('#ruleEnabled')
            page.wait_for_function("()=>!bootstrap.Modal.getInstance(document.querySelector('#addDeliveryRuleModal'))._isTransitioning")
            page.click('#addDeliveryRuleModal .modal-footer .btn-primary')
            page.wait_for_function("()=>!document.body.classList.contains('modal-open')")
            rule = next(r for r in self.db.get_all_delivery_rules(self.owner) if r['keyword']=='收货测试商品')
            self.assertEqual(rule['trigger_mode'],'after_receipt')
            page.evaluate("id=>editDeliveryRule(id)",rule['id'])
            page.wait_for_selector('#editRuleTriggerMode')
            self.assertEqual(page.input_value('#editRuleTriggerMode'),'after_receipt')
            self.assertIn('交易完成',page.inner_text('#editRuleTriggerModeHint'))
            page.select_option('#editRuleTriggerMode','auto')
            page.wait_for_function("()=>!bootstrap.Modal.getInstance(document.querySelector('#editDeliveryRuleModal'))._isTransitioning")
            page.click('#editDeliveryRuleModal .modal-footer .btn-primary')
            page.wait_for_function("()=>!document.body.classList.contains('modal-open')")
            self.assertEqual(self.db.get_delivery_rule_by_id(rule['id'])['trigger_mode'],'auto')
            order_row = page.evaluate('''() => {
                const box=document.createElement("tbody");
                box.innerHTML=createOrderRow({order_id:"101",cookie_id:"shop",order_status:"shipped",
                    receipt_delivery:"待确认收货 · 0/1"});
                return [box.textContent.includes("待确认收货"),box.querySelector('[data-order-action="deliver"]').disabled];
            }''')
            self.assertEqual(order_row,[True,True])
            page.click('#skuOpen')
            page.wait_for_selector('#skuContent:not([hidden])')
            page.select_option('#skuProduct',label='shop · 同名商品 · A')
            page.wait_for_function("()=>document.querySelector('#skuRows').children.length===2")
            page.check('#skuActive')
            rows=page.locator('#skuRows > div')
            for i,card in enumerate(self.cards):
                rows.nth(i).locator('select').first.select_option(str(card))
            rows.nth(1).get_by_label('触发方式').select_option('after_receipt')
            rows.nth(1).get_by_text('付款后仅标记无需物流',exact=False).wait_for()
            rows.nth(1).locator('button').last.click()
            rows.nth(1).get_by_role('status').filter(has_text='交易完成后发券').wait_for()
            page.locator('#skuRows').get_by_text('模拟命中 · 年卡库存',exact=False).wait_for()
            self.assertFalse(sku.active(self.db,self.scope))
            page.click('#skuSave')
            page.get_by_text('已保存，严格匹配已生效').wait_for()
            self.assertTrue(sku.active(self.db,self.scope))
            for width in [1360,360]:
                page.set_viewport_size({'width':width,'height':870})
                self.assertTrue(page.locator('#skuDelivery .modal-body').evaluate(
                    'e=>e.scrollWidth<=e.clientWidth+1 && Array.from(e.querySelectorAll("select")).every(s=>s.getBoundingClientRect().right<=innerWidth)'))
                # Wait for responsive button transitions before measuring the final layout.
                page.locator('#skuDelivery .modal-footer').evaluate("""async footer => {
                    await new Promise(requestAnimationFrame);
                    await Promise.allSettled(footer.getAnimations({subtree:true})
                        .filter(animation => animation instanceof CSSTransition)
                        .map(animation => animation.finished));
                }""")
                self.assertTrue(page.evaluate('''() => {
                    const save = document.querySelector('#skuSave');
                    const close = document.querySelector('#skuDelivery .modal-footer [data-bs-dismiss]');
                    return Math.abs(save.getBoundingClientRect().top-close.getBoundingClientRect().top)<3;
                }'''))
                if os.getenv('SKU_SCREENSHOTS') and width==360:
                    print('PNG:'+base64.b64encode(page.locator('#skuDelivery .modal-content').screenshot()).decode())
            page.click('#skuManual summary')
            page.fill('[aria-label="模拟规格名"]','套餐类型')
            page.fill('[aria-label="模拟规格值"]','季卡')
            page.click('#skuTry')
            page.locator('#skuResult').filter(has_text='将拦截').wait_for()
            page.click('#skuDelivery .modal-footer [data-bs-dismiss]')
            page.wait_for_function("()=>!document.body.classList.contains('modal-open')")
            page.evaluate("skuDeliveryUI.open('shop','A')")
            page.wait_for_selector('#skuRows > div')
            self.assertTrue(page.is_checked('#skuActive'))
            self.assertEqual(rows.first.locator('select').first.input_value(),str(self.cards[0]))
            self.assertEqual(rows.nth(1).get_by_label('触发方式').input_value(),'after_receipt')
            self.assertEqual(rows.first.get_by_label('触发方式').input_value(),'auto')
            self.assertFalse(errors,errors)
            self.assertEqual(self.db.conn.execute('SELECT count(*) FROM data_card_reservations').fetchone()[0],0)
            b.close()
