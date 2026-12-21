"""Synthetic order, seller, permission and encrypted storage regression checks."""
import asyncio
import importlib
import os
from contextlib import chdir
from pathlib import Path
import secrets
import tempfile
import time
from types import SimpleNamespace
import unittest
from unittest import mock

from cryptography.fernet import Fernet
from fastapi.testclient import TestClient
from loguru import logger

from utils import order_recipient as parser, order_shipping as shipping
from utils.order_detail_fetcher import OrderDetailFetcher

OID = '900000000000000001'
URL = 'https://h5api.m.goofish.com/h5/mtop.idle.web.trade.order.detail/1.0/'
PAGE = 'https://www.goofish.com/order-detail?orderId=' + OID + '&role=seller'
FIELDS = dict(name='模拟收件人', phone='10000000001', address='示例省模拟市测试路一号')
SAMPLE = dict(receiverName=FIELDS['name'], receiverMobile=FIELDS['phone'],
              provinceName='示例省', cityName='模拟市', detailAddress='测试路一号')


def payload(*components):
    return dict(api=parser.API, ret=['SUCCESS::ok'], data={'orderId': OID, 'components': list(components)})


def response(data, url=URL):
    return SimpleNamespace(status=200, url=url, headers={'content-type': 'application/json'},
                           json=mock.AsyncMock(return_value=data))


class RecipientTests(unittest.IsolatedAsyncioTestCase):
    async def test_accept_only_current_successful_order_source(self):
        fetcher = OrderDetailFetcher(cookie_string='fake')
        fetcher._reset_amount_capture(OID)
        data = payload(dict(render='orderAddressVO', data=SAMPLE))
        for invalid in [dict(data, ret=['FAIL']), dict(data, api='other'),
                        dict(data, data=dict(data['data'], orderId='999')),
                        dict(data, bizOrderId='999')]:
            await fetcher._process_order_detail_response(response(invalid), OID)
        await fetcher._process_order_detail_response(response(data, URL.replace('goofish.com', 'demo.invalid')), OID)
        self.assertFalse(fetcher._recipient)
        await fetcher._process_order_detail_response(response(data), OID)
        self.assertEqual(fetcher._recipient, FIELDS)
        fetcher._reset_amount_capture('other-order')
        await fetcher._process_order_detail_response(response(data), OID)
        self.assertFalse(fetcher._recipient)

    async def test_detail_fetch_and_reset_no_network(self):
        fetcher = OrderDetailFetcher(cookie_string='fake')
        fetcher.page = mock.MagicMock(url=PAGE)
        fetcher.page.title = mock.AsyncMock(return_value='详情')
        fetcher.page.wait_for_load_state = mock.AsyncMock()
        fetcher._ensure_browser_ready = mock.AsyncMock(return_value=True)
        fetcher._get_sku_content = mock.AsyncMock(return_value={'amount': '22', 'quantity': '1'})
        fetcher._get_order_status = mock.AsyncMock(return_value='pending_ship')
        fetcher._get_order_time_fields = mock.AsyncMock(return_value={})

        async def open_page(*args, **kwargs):
            data = payload(dict(render='logisticsInfoVO', data={'receiverInfo': SAMPLE}))
            await fetcher._process_order_detail_response(response(data), OID)
            return SimpleNamespace(status=200)
        fetcher.page.goto = open_page
        with mock.patch('utils.order_detail_fetcher.asyncio.sleep', new=mock.AsyncMock()):
            result = await fetcher.fetch_order_detail(OID, force_refresh=True)
        self.assertEqual(result.pop('_recipient'), FIELDS)
        self.assertNotIn(FIELDS['phone'], repr(result))
        self.assertEqual(result['amount'], '22')
        self.assertFalse(fetcher._recipient)

    def test_no_seller_return_recommendation_or_ambiguous_data(self):
        for render in ['sellerInfoVO', 'returnAddressVO', 'recommendVO', 'buyerInfoVO', 'itemInfo']:
            data = payload(dict(render=render, data={'addressInfo': SAMPLE}))['data']
            self.assertFalse(parser.from_data(data, OID))
        rows = [dict(render='addressVO', data=SAMPLE), dict(render='receiverVO', data=dict(SAMPLE, receiverName='其他人'))]
        self.assertIsNone(parser.from_data(payload(*rows)['data'], OID))
        self.assertFalse(parser.from_data({'receiverInfo': dict(SAMPLE, orderId='999')}, OID))
        self.assertFalse(parser.from_data({'buyerInfoVO': {'name': '昵称', 'mobile': FIELDS['phone']}}, OID))

    def test_separate_components_and_nested_rows(self):
        self.assertFalse(parser.from_data(payload(
            dict(render='addressVO', data={'address': FIELDS['address']}),
            dict(render='receiverVO', data={'name': FIELDS['name'], 'mobile': FIELDS['phone']}))['data'], OID))
        self.assertEqual(parser.from_data({'receiverName': FIELDS['name'], 'receiverMobile': FIELDS['phone'],
            'receiverAddress': {'fullAddress': FIELDS['address']}}, OID), FIELDS)
        self.assertEqual(parser.from_data({'addressInfo': {'rows': [
            {'label': k, 'value': FIELDS[v]} for k, v in [('收货地址','address'), ('手机号','phone'), ('收货人','name')]]}},
            OID), FIELDS)
        fetcher = OrderDetailFetcher(cookie_string='fake')
        data = payload(dict(render='orderAddressVO', data={'rows': [
            {'title':'城市', 'value': '模拟市'}, {'title':'实付', 'value':'998.00'},
            {'title':'数量', 'value':'18'}]}))
        self.assertFalse(fetcher._extract_amount_candidates_from_payload(data))
        self.assertFalse(fetcher._extract_sku_candidates_from_payload(data))
        self.assertFalse(fetcher._extract_quantity_candidates_from_payload(data))
        self.assertFalse(fetcher._parse_sku_content('收货人:模拟收件人'))
        self.assertFalse(parser.from_data(dict(orderId='other', receiverInfo=SAMPLE), OID))

    def test_multiline_and_combined_fields(self):
        for text in ['收货人：模拟收件人 10000000001\n收货地址：示例省模拟市测试路一号',
                     '收货地址\n模拟收件人 10000000001\n示例省模拟市测试路一号',
                     '收货人\n模拟收件人\n电话\n10000000001\n收货地址\n示例省模拟市测试路一号',
                     '收货人：模拟收件人，联系电话：10000000001，收货地址：示例省模拟市测试路一号']:
            self.assertEqual(parser.from_page(PAGE, text, OID, True), FIELDS)
        self.assertFalse(parser.from_page(PAGE, '收货地址：地址一\n收货地址：地址二', OID, True))

    def test_labelled_page_and_order_boundaries(self):
        text = '订单编号：' + OID + '\n收货信息\n收货人：小王\n手机号：100****0001\n收货地址：模拟市测试街\n商品信息\n'
        expected = dict(name='小王', phone='100****0001', address='模拟市测试街')
        self.assertEqual(parser.from_page(PAGE, text, OID, False), expected)
        self.assertFalse(parser.from_page(PAGE, text.replace(OID, '123456789'), OID, True))
        self.assertFalse(parser.from_page(PAGE.replace('seller', 'buyer'), text, OID, True))
        self.assertFalse(parser.from_page(PAGE, '卖家信息\n电话：10000000001\n退货地址：其他市', OID, True))
        self.assertFalse(parser.from_page(PAGE, '收货地址：模拟市测试街', OID, False))
        self.assertEqual(parser.from_page(PAGE, '收货信息\n小王 100****0001\n模拟市测试街', OID, True), expected)


class ShippingTests(unittest.TestCase):
    def setUp(self):
        self.static = Path(__file__).resolve().parents[1] / 'static'
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(chdir(root))
        self.enterContext(mock.patch.dict(os.environ, {
            'DB_PATH': str(root / 'init.db'), 'SQL_LOG_ENABLED': 'false',
            'SECRET_ENCRYPTION_KEY': Fernet.generate_key().decode(),
        }))
        self.enterContext(mock.patch.object(logger, '_log'))
        self.enterContext(mock.patch('file_log_collector.setup_file_logging'))
        module = importlib.import_module('db_manager')
        self.server = importlib.import_module('reply_server')
        self.db = module.DBManager(str(root / 'case.db'))
        self.addCleanup(self.db.close)
        for target in (module, self.server):
            self.enterContext(mock.patch.object(target, 'db_manager', self.db))
        self.db.create_user('seller', 'seller@example.invalid', secrets.token_urlsafe(16))
        self.uid = self.db.get_user_by_username('seller')['id']
        self.admin = self.db.get_user_by_username('admin')['id']
        self.db.save_cookie('shop', 'synthetic', self.uid)
        self.db.save_cookie('other', 'synthetic', self.admin)
        self.assertTrue(self.db.insert_or_update_order(OID, cookie_id='shop', amount='22', order_status='pending_ship'))
        self.enterContext(mock.patch.object(self.server, 'SESSION_TOKENS', {
            name: dict(username=name, user_id=uid, is_admin=name == 'admin', timestamp=time.time())
            for name, uid in [('seller', self.uid), ('admin', self.admin)]
        }))
        self.client = TestClient(self.server.app)
        self.addCleanup(self.client.close)
        self.headers = {'Authorization': 'Bearer seller'}
        self.url = '/api/orders/' + OID + '/shipping'

    def view(self):
        return self.client.get(self.url + '?reveal=true', headers=self.headers).json()['records']

    def capture(self, fields=FIELDS):
        return shipping.capture(self.db, self.uid, 'shop', OID, fields)

    def test_encryption_hidden_list_and_backup_isolation(self):
        self.assertTrue(self.capture())
        row = self.db.conn.execute('SELECT encrypted FROM order_shipping').fetchone()[0]
        self.assertTrue(row.startswith('enc$'))
        self.assertNotIn(FIELDS['phone'], row)
        masked = self.client.get(self.url, headers=self.headers)
        self.assertIn('no-store', masked.headers['cache-control'])
        self.assertIn('****0001', masked.text)
        self.assertEqual(self.view()['latest']['fields'], FIELDS)
        backup = self.db.export_backup(self.uid)
        for obj in [masked.text, self.db.get_order_by_id(OID), self.db.get_orders_by_cookie('shop'),
                    self.client.get('/api/orders', headers=self.headers).text, backup, self.db.export_backup()]:
            self.assertNotIn('order_shipping', str(obj))
            for secret in FIELDS.values():
                self.assertNotIn(secret, str(obj))
        self.assertTrue(self.db.import_backup(backup, user_id=self.uid))
        self.assertEqual(self.view()['latest']['fields'], FIELDS)
        backup['data']['order_shipping'] = {'columns': [], 'rows': []}
        self.assertFalse(self.db.import_backup(backup, user_id=self.uid))

    def test_encryption_failure_does_not_overwrite_or_expose_data(self):
        self.assertTrue(self.capture())
        with mock.patch.object(self.db, 'secret_fernet', Fernet(Fernet.generate_key())):
            resp = self.client.get(self.url + '?reveal=true', headers=self.headers)
            self.assertEqual(resp.status_code, 503)
            self.assertNotIn(FIELDS['phone'], resp.text)
            self.assertFalse(self.capture(dict(FIELDS, name='其他人')))
        self.assertEqual(self.view()['latest']['fields'], FIELDS)
        backup = self.db.export_backup()
        self.assertTrue(self.db.import_backup(backup))
        self.assertEqual(self.view()['latest']['fields'], FIELDS)

    def test_permissions_session_and_ownership(self):
        from utils.access_control import MemberInput
        self.assertTrue(self.capture())
        self.assertFalse(self.db.insert_or_update_order(OID, cookie_id='other'))
        token = self.db.create_external_api_token(self.uid, 'example', ['orders:read'])['token']
        for headers, code in [({}, 401), ({'Authorization': 'Bearer admin'}, 404),
                              ({'Authorization': 'Bearer ' + token}, 401)]:
            self.assertEqual(self.client.get(self.url + '?reveal=true', headers=headers).status_code, code)
            self.assertEqual(self.client.put(self.url, headers=headers, json={}).status_code, code)
        group = self.db.access.profile(self.uid)['group_id']
        self.db.access.set_member(self.uid, MemberInput(group_id=group, overrides={'orders': False}))
        self.assertEqual(self.client.get(self.url, headers=self.headers).status_code, 403)
        self.assertEqual(self.client.put(self.url, headers=self.headers, json={}).status_code, 403)
        self.assertFalse(self.capture(dict(FIELDS, name='无权修改')))

    def test_platform_snapshots_partial_mask_manual_and_clear(self):
        def change(action, revision='', fields=None):
            return self.client.put(self.url, headers=self.headers, json=dict(
                revision=revision, action=action, fields=fields))
        self.assertEqual(change('save', fields={'phone': 'not a number'}).status_code, 400)
        self.assertEqual(change('save', fields={'address': '<b>invalid</b>'}).status_code, 400)
        manual = {'phone': '10000000009'}
        resp = change('save', fields=manual)
        self.assertEqual(resp.status_code, 200)
        self.assertNotIn(manual['phone'], resp.text)
        self.assertTrue(self.capture())
        self.assertFalse(self.capture({'phone': '100****0001'}))
        self.assertFalse(self.capture({}))
        self.assertFalse(self.capture(FIELDS))
        self.assertTrue(self.capture(dict(FIELDS, address='第二个模拟地址')))
        data = self.view()
        self.assertEqual(data['manual']['fields'], manual)
        self.assertEqual(data['first']['fields'], FIELDS)
        self.assertEqual(data['latest']['fields']['address'], '第二个模拟地址')
        self.assertEqual(change('clear', resp.json()['revision']).status_code, 409)
        rev = self.client.get(self.url, headers=self.headers).json()['revision']
        res = change('remove_manual', rev)
        self.assertNotIn('manual', self.view())
        self.assertEqual(change('clear', res.json()['revision']).status_code, 200)
        self.assertFalse(self.view())

    def test_order_delete_and_account_transfer(self):
        self.assertTrue(self.capture())
        self.db.delete_order(OID, 'shop')
        self.assertFalse(self.db.conn.execute('SELECT 1 FROM order_shipping').fetchone())
        self.db.insert_or_update_order(OID, cookie_id='shop')
        self.assertTrue(self.capture())
        self.db.save_cookie('shop', 'synthetic', self.admin)
        self.assertFalse(self.capture())
        self.assertFalse(self.db.conn.execute('SELECT 1 FROM order_shipping').fetchone())

    def test_history_and_wrong_order(self):
        from utils.order_history_sync import OrderHistoryPageFetcher
        raw = {'commonData': {'orderId': OID}, 'addressInfoVO': SAMPLE}
        candidate = OrderHistoryPageFetcher._normalize_order_candidate(None, raw)
        self.assertEqual(candidate['_recipient'], FIELDS)
        result = dict(order_id='00000', _recipient=FIELDS)
        save = self.server._save_history_order_detail_result
        self.assertFalse(save('shop', candidate, result, self.uid))
        self.assertFalse(self.view())
        result = dict(order_id=OID, _recipient=FIELDS)
        self.assertTrue(save('shop', candidate, result, self.uid))
        self.assertNotIn('_recipient', result)
        self.assertEqual(self.view()['latest']['fields'], FIELDS)

    def test_pre_shipment_boundary_and_late_status_regression(self):
        original = dict(FIELDS, address='第一处模拟地址')
        self.assertTrue(shipping.capture(self.db, self.uid, 'shop', OID, original, status='pending_ship'))
        self.assertTrue(shipping.capture(self.db, self.uid, 'shop', OID, FIELDS, status='pending_ship'))
        self.assertTrue(self.db.insert_or_update_order(OID, cookie_id='shop', order_status='shipped'))
        self.assertTrue(self.capture(dict(FIELDS, address='发货后的模拟地址')))
        self.assertEqual(self.view()['first']['fields'], original)
        self.assertEqual(self.view()['pre_ship']['fields'], FIELDS)
        self.assertTrue(self.db.insert_or_update_order(OID, cookie_id='shop', order_status='pending_ship'))
        shipping.capture(self.db, self.uid, 'shop', OID, original, status='pending_ship')
        self.assertEqual(self.view()['pre_ship']['fields'], FIELDS)
        masked = self.client.get(self.url, headers=self.headers)
        self.assertTrue(masked.json()['closed'])
        self.assertNotIn(FIELDS['phone'], masked.text)
        self.assertNotIn(FIELDS['address'], masked.text)
        self.assertNotIn(FIELDS['address'], self.db.conn.execute('SELECT encrypted FROM order_shipping').fetchone()[0])
        payload = dict(action='save', revision=masked.json()['revision'], fields={'address':'手动修改地址'})
        self.assertEqual(self.client.put(self.url, headers=self.headers, json=payload).status_code, 200)
        self.assertEqual(self.view()['pre_ship']['fields'], FIELDS)
        self.assertTrue(self.db.import_backup(self.db.export_backup(self.uid), self.uid))
        self.assertEqual(self.view()['pre_ship']['fields'], FIELDS)

    def test_shipped_or_uncertain_observation_is_not_pre_shipment(self):
        self.assertTrue(self.capture())
        self.assertNotIn('pre_ship', self.view())
        self.assertTrue(self.db.insert_or_update_order(OID, cookie_id='shop', order_status='completed'))
        shipping.capture(self.db, self.uid, 'shop', OID, dict(FIELDS, address='后续模拟地址'), status='pending_ship')
        self.assertNotIn('pre_ship', self.view())
        self.assertTrue(self.client.get(self.url, headers=self.headers).json()['closed'])

    def test_upgrade_preexisting_orders_and_no_fake_backfill(self):
        import sqlite3
        db = sqlite3.connect(':memory:')
        self.addCleanup(db.close)
        cur = db.cursor()
        cur.execute("CREATE TABLE orders(order_id TEXT, cookie_id TEXT, order_status TEXT, pre_refund_status TEXT)")
        cur.execute("CREATE TABLE delivery_finalization_states(order_id TEXT)")
        cur.execute("CREATE TABLE users(id INTEGER)")
        cur.execute("CREATE TABLE cookies(id TEXT, user_id INTEGER)")
        cur.executemany("INSERT INTO orders VALUES(?, 'shop', ?, ?)", [
            ('1','pending_ship',None), ('2','shipped',None), ('3','refunding','shipped'),
            ('4','pending_ship',None), ('5','partial_success',None)])
        cur.execute("INSERT INTO delivery_finalization_states VALUES('4')")
        shipping.initialize(cur)
        shipping.initialize(cur)
        self.assertEqual(cur.execute("SELECT shipping_closed FROM orders ORDER BY order_id").fetchall(),
                         [(0,), (1,), (1,), (1,), (1,)])
        self.assertFalse(cur.execute('SELECT 1 FROM order_shipping').fetchone())

    def test_first_unit_or_pending_confirmation_closes_window(self):
        for index, state in enumerate(['sent', 'finalized'], start=1):
            oid = OID + str(index)
            self.db.insert_or_update_order(oid, cookie_id='shop', order_status='pending_ship')
            shipping.capture(self.db, self.uid, 'shop', oid, FIELDS, status='pending_ship')
            self.assertTrue(self.db.upsert_delivery_finalization_state(oid, cookie_id='shop', status=state))
            shipping.capture(self.db, self.uid, 'shop', oid, dict(FIELDS, name='其他人'), status='pending_ship')
            data = shipping.view(self.db, self.uid, oid, True)
            self.assertTrue(data['closed'])
            self.assertEqual(data['records']['pre_ship']['fields'], FIELDS)

    def test_pre_send_refresh_failed_retry_and_concurrent_capture(self):
        import XianyuAutoAsync as x
        from collections import defaultdict
        live = x.XianyuLive.__new__(x.XianyuLive)
        live.cookie_id, live.user_id, live.myid = 'shop', self.uid, 'seller'
        live.cookies_str, live.order_status_handler = 'synthetic', None
        live.order_detail_retry_tasks = {}
        live._order_detail_locks = defaultdict(asyncio.Lock)
        live._order_detail_lock_times = {}
        self.enterContext(mock.patch.object(x, 'db_manager', self.db))
        changed = dict(FIELDS, address='重试时的新地址')
        fetch = self.enterContext(mock.patch('utils.order_detail_fetcher.fetch_order_detail_simple',
            new=mock.AsyncMock(side_effect=[dict(order_id=OID, order_status='pending_ship',
                amount='999', quantity='20', _recipient=f) for f in (FIELDS, changed)])))
        async def run():
            with self.assertRaisesRegex(RuntimeError, '发送失败'):
                async with shipping.sending(live, OID):
                    data = shipping.view(self.db, self.uid, OID, True)
                    self.assertEqual(data['records']['pre_ship']['fields'], FIELDS)
                    raise RuntimeError('发送失败')
            self.assertFalse(shipping.view(self.db, self.uid, OID)['closed'])
            async with shipping.sending(live, OID):
                shipping.capture(self.db, self.uid, 'shop', OID, dict(FIELDS, address='并发获取'), status='pending_ship')
                self.assertEqual(shipping.view(self.db, self.uid, OID, True)['records']['pre_ship']['fields'], changed)
            async with shipping.sending(live, OID):
                pass
        asyncio.run(run())
        self.assertEqual(fetch.await_count, 2)
        self.assertTrue(fetch.await_args.kwargs['force_refresh'])
        self.assertEqual(self.db.get_order_by_id(OID)['amount'], '22')
        self.assertTrue(self.client.get(self.url, headers=self.headers).json()['closed'])
        self.assertEqual(self.view()['pre_ship']['fields'], changed)

    def test_failed_refresh_keeps_last_valid_pending_record_and_continues(self):
        shipping.capture(self.db, self.uid, 'shop', OID, FIELDS, status='pending_ship')
        live = SimpleNamespace(cookie_id='shop', user_id=self.uid, cookies_str='synthetic',
                               fetch_order_detail_info=mock.AsyncMock(side_effect=asyncio.TimeoutError()))
        async def run():
            async with shipping.sending(live, OID):
                return True
        self.assertTrue(asyncio.run(run()))
        self.assertEqual(self.view()['pre_ship']['fields'], FIELDS)
        self.assertTrue(shipping.view(self.db, self.uid, OID)['closed'])

    def test_no_pre_send_fetch_for_wrong_owner_and_recent_detail(self):
        live = SimpleNamespace(cookie_id='shop', user_id=self.admin, cookies_str='synthetic',
                               fetch_order_detail_info=mock.AsyncMock())
        async def run():
            async with shipping.sending(live, OID):
                pass
            self.assertFalse(shipping.view(self.db, self.uid, OID)['closed'])
            live.user_id = self.uid
            shipping.remember_check(live, self.uid, OID)
            async with shipping.sending(live, OID):
                pass
        asyncio.run(run())
        live.fetch_order_detail_info.assert_not_awaited()
        self.assertTrue(shipping.view(self.db, self.uid, OID)['closed'])

    def test_live_order_and_manual_refresh(self):
        import cookie_manager
        import XianyuAutoAsync as x
        from collections import defaultdict
        live = x.XianyuLive.__new__(x.XianyuLive)
        live.cookie_id, live.user_id, live.myid = 'shop', self.uid, 'seller'
        live.cookies_str, live.order_status_handler = 'synthetic', None
        live.order_detail_retry_tasks = {}
        live._order_detail_locks = defaultdict(asyncio.Lock)
        live._order_detail_lock_times = {}
        self.enterContext(mock.patch.object(x, 'db_manager', self.db))
        self.enterContext(mock.patch.object(cookie_manager, 'manager', SimpleNamespace(
            get_xianyu_instance=lambda _: live)))
        async def on_loop(account, task, timeout):
            return await task()
        self.enterContext(mock.patch.object(self.server, '_run_live_instance_on_manager_loop', on_loop))
        latest = dict(FIELDS, address='另一个模拟地址')
        fetch = self.enterContext(mock.patch('utils.order_detail_fetcher.fetch_order_detail_simple',
            new=mock.AsyncMock(side_effect=[dict(order_id=OID, order_status='pending_ship',
                amount='22', quantity='1', _recipient=fields) for fields in (FIELDS, latest)])))
        self.db.delete_order(OID, 'shop')
        result = asyncio.run(live.fetch_order_detail_info(OID, buyer_id='93777777'))
        self.assertIsNotNone(result)
        self.assertNotIn('_recipient', result)
        self.assertEqual(self.view()['latest']['fields'], FIELDS)
        self.assertEqual(self.view()['pre_ship']['fields'], FIELDS)
        resp = self.client.post(self.url.replace('/shipping', '/refresh'), headers=self.headers)
        self.assertTrue(resp.json()['success'])
        self.assertNotIn(latest['address'], resp.text)
        self.assertTrue(fetch.await_args.kwargs['force_refresh'])
        self.assertEqual(self.view()['latest']['fields'], latest)
        self.assertEqual(self.view()['first']['fields'], FIELDS)
        self.assertNotIn(FIELDS['phone'], str(logger._log.call_args_list))

    def test_browser_order_detail(self):
        from playwright.sync_api import sync_playwright
        from urllib.parse import urlsplit
        from utils.static_assets import inject_admin_asset_versions
        self.assertTrue(shipping.capture(self.db, self.uid, 'shop', OID, FIELDS, status='pending_ship'))
        self.db.insert_or_update_order(OID, cookie_id='shop', order_status='shipped')
        errors, refreshes = [], []
        def route(r):
            req = r.request
            u = urlsplit(req.url)
            p = u.path
            if u.netloc != 'demo.test':
                return r.abort()
            if p == '/admin':
                html = inject_admin_asset_versions((self.static / 'index.html').read_text(encoding='utf8'), self.static)
                return r.fulfill(content_type='text/html', body=html)
            if p == self.url.replace('/shipping', '/refresh'):
                refreshes.append(req.method)
                self.capture(dict(FIELDS, address='另一个模拟地址'))
                return r.fulfill(json=dict(success=True, updated=True, new_status='completed'))
            if p.startswith('/static/') or p in ('/verify', '/registration-status',
                    '/api/login-captcha-enabled', self.url, '/api/orders'):
                resp = self.client.request(req.method, p + ('?' + u.query if u.query else ''),
                    headers={'Authorization':req.headers.get('authorization',''), 'Content-Type':'application/json'},
                    content=req.post_data)
                return r.fulfill(status=resp.status_code, body=resp.content,
                    content_type=resp.headers.get('content-type','text/plain'))
            if p.startswith(('/cookies', '/accounts')):
                return r.fulfill(json=[])
            return r.fulfill(json={'success':True, 'data':[]})

        with sync_playwright() as pw:
            if not Path(pw.chromium.executable_path).is_file():
                self.skipTest('Chromium not installed')
            b = pw.chromium.launch(headless=True, args=['--no-sandbox'])
            page = b.new_page(viewport={'width':1360, 'height':900})
            page.set_default_timeout(5000)
            page.route('**/*', route)
            page.on('dialog', lambda d:d.accept())
            page.on('pageerror', lambda e:errors.append(str(e)[:90]))
            page.add_init_script("localStorage.setItem('auth_token','seller')")
            page.goto('http://demo.test/admin', wait_until='domcontentloaded')
            page.wait_for_function('window.mountOrderShipping && window.showOrderDetail')
            def open_order():
                page.evaluate("""oid => { allOrdersData = [{cookie_id:'shop',order_id:oid,order_status:'pending_ship'}];
                                      return showOrderDetail(oid) }""", OID)
            open_order()
            panel = page.locator('[data-order-shipping]')
            def click(title):
                panel.get_by_role('button', name=title, exact=True).click()
            panel.get_by_text('发货前收货信息', exact=True).wait_for()
            panel.get_by_text('已锁定', exact=True).wait_for()
            panel.get_by_text('****0001').first.wait_for()
            self.assertNotIn(FIELDS['phone'], panel.inner_text())
            click('查看收货信息')
            panel.get_by_text(FIELDS['phone']).first.wait_for()
            click('隐藏')
            panel.get_by_text('****0001').first.wait_for()
            click('手动补录')
            panel.locator('input[type=tel]').fill('10000000009')
            panel.locator('textarea').fill('手动补录模拟街道' * 15)
            click('保存补录')
            panel.get_by_text('****0009').wait_for()
            click('刷新订单')
            panel.get_by_text('首次获取').wait_for()
            self.assertEqual(refreshes, ['POST'])
            click('查看收货信息')
            panel.get_by_text('另一个模拟地址').wait_for()
            for width in (1360, 375, 320):
                page.set_viewport_size({'width':width,'height':810})
                self.assertTrue(panel.evaluate("el => el.scrollWidth <= el.clientWidth + 1"), width)
            self.assertNotIn(FIELDS['phone'], page.evaluate('JSON.stringify([localStorage,sessionStorage])'))
            page.click('#orderDetailModal .modal-footer [data-bs-dismiss]')
            page.wait_for_selector('#orderDetailModal', state='hidden')
            self.assertNotIn(FIELDS['phone'], panel.text_content())
            open_order()
            click('编辑补录')
            self.assertEqual(panel.locator('input[type=tel]').input_value(), '10000000009')
            click('取消')
            click('删除补录')
            panel.get_by_role('button', name='手动补录').wait_for()
            click('清除记录')
            panel.get_by_text('没有留存发货前', exact=False).wait_for()
            self.assertFalse(self.view())
            self.assertFalse(errors)
            b.close()
