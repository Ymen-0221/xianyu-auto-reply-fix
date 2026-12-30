"""在临时 SQLite 与 Chromium 内验证组继承、动态鉴权和管理界面。"""
import asyncio
from contextlib import chdir
import importlib
import os
from pathlib import Path
import secrets
import tempfile
import time
import unittest
from unittest import mock

from cryptography.fernet import Fernet
from fastapi.testclient import TestClient
from loguru import logger

from utils.access_control import FEATURES, initialize_access


class AccessTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(__file__).resolve().parents[1]
        directory = self.enterContext(tempfile.TemporaryDirectory())
        self.enterContext(chdir(directory))
        self.enterContext(mock.patch.dict(os.environ, {
            'SECRET_ENCRYPTION_KEY': Fernet.generate_key().decode(),
            'DB_PATH': str(Path(directory) / 'initial.db'), 'SQL_LOG_ENABLED': 'false',
        }))
        self.enterContext(mock.patch.object(logger, '_log'))
        self.enterContext(mock.patch('file_log_collector.setup_file_logging'))
        db_module = importlib.import_module('db_manager')
        self.server = importlib.import_module('reply_server')
        self.db = db_module.DBManager(str(Path(directory) / 'case.db'))
        self.addCleanup(self.db.close)
        for module in (db_module, self.server):
            self.enterContext(mock.patch.object(module, 'db_manager', self.db))
        self.db.create_user('seller', 'seller@example.invalid', secrets.token_urlsafe(16))
        self.uid = self.db.get_user_by_username('seller')['id']
        self.admin_id = self.db.get_user_by_username('admin')['id']
        self.enterContext(mock.patch.object(self.server, 'SESSION_TOKENS', {
            name: dict(username=name, user_id=uid, is_admin=name == 'admin', timestamp=time.time())
            for name, uid in [('seller', self.uid), ('admin', self.admin_id)]
        }))
        self.client = TestClient(self.server.app)
        self.addCleanup(self.client.close)
        self.admin = {'Authorization': 'Bearer admin'}
        self.seller = {'Authorization': 'Bearer seller'}
        self.groups = '/admin/permission-groups'
        self.member = f'/admin/users/{self.uid}/permissions'
        self.initial = self.db.access.groups()[0]['id']

    def create(self, *keys):
        response = self.client.post(self.groups, headers=self.admin, json={'name': '试用', 'permissions': keys})
        self.assertEqual(response.status_code, 200)
        return response.json()['id']

    def assign(self, group_id, **overrides):
        response = self.client.put(self.member, headers=self.admin, json=dict(group_id=group_id, overrides=overrides))
        self.assertEqual(response.status_code, 200)
        return response.json()['permissions']

    def test_upgrade_existing_users_and_cleanup(self):
        with self.db.conn as conn:
            # 模拟在权限功能上线前已经注册的普通用户。
            conn.execute('DELETE FROM user_permissions')
            conn.execute('DELETE FROM permission_groups')
            initialize_access(conn.cursor())
        self.assertEqual(self.db.access.profile(self.uid)['permissions'], list(FEATURES))
        self.assertTrue(self.db.access.profile(self.admin_id)['is_admin'])
        self.assertEqual(self.db.access.groups()[0]['members'], 1)
        with self.db.conn as conn:
            conn.execute('DELETE FROM users WHERE id=?', (self.uid,))
        self.assertIsNone(conn.execute('SELECT 1 FROM user_permissions WHERE user_id=?', (self.uid,)).fetchone())
        self.assertEqual(self.client.get('/cards', headers=self.seller).status_code, 401)

    def test_inherit_reassign_revert_and_delete(self):
        self.assertEqual(self.db.access.profile(self.uid)['permissions'], list(FEATURES))
        group = self.create('orders', 'items')
        path = self.groups + '/' + str(group)
        self.assertEqual(set(self.assign(group, orders=False, ai=True)), {'items', 'ai'})
        self.assertEqual(self.client.delete(path, headers=self.admin).status_code, 409)
        result = self.client.put(path, headers=self.admin, json=dict(name='新组名', permissions=['chat', 'orders']))
        self.assertEqual(result.status_code, 200)
        verify = self.client.get('/verify', headers=self.seller).json()
        self.assertEqual(set(verify['permissions']), {'chat', 'ai'})
        self.assertEqual(set(self.assign(group)), {'chat', 'orders'})
        self.assign(self.initial)
        self.assertEqual(self.client.delete(path, headers=self.admin).status_code, 200)
        self.assertEqual(self.client.delete(self.groups + '/' + str(self.initial), headers=self.admin).status_code, 409)

    def test_registration_uses_new_default_only_and_survives_init(self):
        group = self.create('reply')
        path = self.groups + '/' + str(group)
        self.assertEqual(self.client.put(path + '/default', headers=self.admin).status_code, 200)
        self.db.set_system_setting('registration_enabled', 'true')
        with mock.patch.object(self.db, 'verify_email_code', return_value=True):
            result = self.client.post('/register', json=dict(username='new', email='new@example.invalid',
                verification_code='123456', password=secrets.token_urlsafe(16)))
        self.assertTrue(result.json()['success'])
        uid = self.db.get_user_by_username('new')['id']
        with self.db.conn:
            initialize_access(self.db.conn.cursor())
        self.assertEqual(self.db.access.profile(uid)['permissions'], ['reply'])
        self.assertEqual(self.db.access.profile(self.uid)['group_id'], self.initial)
        self.assertEqual(sum(g['is_default'] for g in self.db.access.groups()), 1)
        self.assertEqual(self.client.delete(path, headers=self.admin).status_code, 409)

    def test_admin_validation_and_live_session(self):
        spec = {'name': '试用', 'permissions': []}
        for headers, code in [({}, 401), (self.seller, 403)]:
            self.assertEqual(self.client.post(self.groups, headers=headers, json=spec).status_code, code)
        group = self.create()
        for name, keys, status in [('试用', [], 409), ('  ', [], 400), ('未知', ['admin'], 400)]:
            result = self.client.post(self.groups, headers=self.admin, json=dict(name=name, permissions=keys))
            self.assertEqual(result.status_code, status)
        for uid, keys, status in [(self.admin_id, {}, 400), (self.uid, {'admin': True}, 400),
                                  (self.uid, {'reply': 'false'}, 422)]:
            result = self.client.put(f'/admin/users/{uid}/permissions', headers=self.admin,
                                     json=dict(group_id=group, overrides=keys))
            self.assertEqual(result.status_code, status)
        self.assign(group)
        for path in ('/items', '/api/orders', '/cards', '/api/message-filters', '/notification-channels',
                     '/delivery-rules', '/api/chat/accounts', '/api/blacklist/personal', '/backup/export',
                     '/keywords/account', '/ai-reply-settings', '/product-materials', '/api/external-tokens'):
            with self.subTest(path=path):
                self.assertEqual(self.client.get(path, headers=self.seller).status_code, 403)
        self.assertEqual(self.client.post('/cookies', headers=self.seller, json={}).status_code, 403)
        self.assign(group, cards=True)
        self.assertEqual(self.client.get('/cards', headers=self.seller).status_code, 200)
        for admin, code in [(True, 200), (False, 403)]:
            self.db.update_user_admin_status(self.uid, admin)
            self.assertEqual(self.client.get('/admin/users', headers=self.seller).status_code, code)

    def test_item_draft_and_live_reference_permissions(self):
        self.db.save_cookie('shop','synthetic',self.uid)
        self.db.save_item_info('shop','item',{'title':'手机'})
        self.db.update_item_reply('shop','item','仅支持苹果系统')
        self.db.save_chat_message('shop','chat','buyer','模拟','能联机吗', item_id='item',direction=2)
        self.db.save_chat_message('shop','chat','shop','模拟','支持四人联机', item_id='item',direction=1,reply_source='手动')
        group = self.create('ai')
        self.assign(group)
        draft = dict(item_id='item',message='能用吗',history=[{'question':'你好','answer':'在的'}],
                     draft_settings=dict(model_name='mock',api_type='ollama',ai_enabled=False,
                                         use_item_chat_history_as_prompt=True,use_auto_reply_as_prompt=True))
        def trial():
            return self.client.post('/ai-reply-test/shop', headers=self.seller, json=draft)
        with mock.patch.object(self.server.ai_reply_engine, 'generate_reply', return_value='测试') as model:
            self.assertEqual(trial().status_code,403)
            model.assert_not_called()
            self.assign(group, items=True, chat=True, reply=True)
            res = trial()
            self.assertEqual(res.status_code,200)
            self.assertIn('四人联机', res.json()['item_context'])
            self.assertIn('仅支持苹果系统', res.json()['item_context'])
            self.assertTrue(model.call_args.kwargs['is_test'])
            self.assertEqual(model.call_args.kwargs['test_history'][0].question,'你好')
            self.assign(group, items=True)
            res = trial()
            self.assertEqual(res.status_code,200)
            self.assertNotIn('四人联机', res.text)
            self.assertNotIn('仅支持苹果系统', res.text)

    def test_model_discovery_and_sku_routes_enforce_live_permissions(self):
        group = self.create('delivery')
        self.assign(group)
        path = '/delivery-rules/item-specs'
        with mock.patch.object(self.server.ai_reply_engine, 'list_models', return_value={'models': []}) as fetch:
            self.assertEqual(self.client.post('/ai-reply-models', headers=self.seller, json={}).status_code, 403)
            fetch.assert_not_called()
            self.assign(group, ai=True)
            self.assertEqual(self.client.post('/ai-reply-models', headers=self.seller, json={}).status_code, 200)
            fetch.assert_called_once()
        for overrides in ({}, {'items': True, 'delivery': False}):
            self.assign(group, **overrides)
            self.assertEqual(self.client.get(path, headers=self.seller).status_code, 403)
            self.assertEqual(self.client.post(path + '/A/refresh', headers=self.seller).status_code, 403)
        self.assign(group, items=True)
        self.assertEqual(self.client.get(path, headers=self.seller).status_code, 200)

    def test_external_and_automatic_revocation(self):
        token = self.db.create_external_api_token(self.uid, 'example', ['products:read'])['token']
        headers = {'Authorization': 'Bearer ' + token}
        group = self.create('items', 'delivery')
        self.assign(group)
        self.assertTrue(self.db.access.allows(self.uid, 'delivery'))
        self.assertEqual(self.client.get('/cookies', headers=headers).status_code, 403)
        self.assign(group, external=True, delivery=False)
        self.assertEqual(self.client.get('/cookies', headers=headers).status_code, 200)
        from XianyuAutoAsync import XianyuLive
        live = mock.Mock(user_id=self.uid)
        live._feature_enabled = lambda key: XianyuLive._feature_enabled(live, key)
        self.assertFalse(XianyuLive.can_auto_delivery(live, 'no-real-order'))
        self.assertFalse(XianyuLive.is_auto_comment_enabled(live))
        self.assertFalse(live._feature_enabled('ai'))


    def test_external_scope_and_member_permissions_are_both_required(self):
        scopes = ['accounts:read', 'cards:read', 'cards:write', 'delivery:read',
                  'delivery:write', 'messages:read', 'messages:send', 'products:read']
        headers = {'X-API-Token': self.db.create_external_api_token(self.uid, 'test', scopes)['token']}
        group = self.create('external')
        self.assign(group)
        for path in ['/cookies/details', '/system-settings', '/cards', '/delivery-rules',
                     '/api/chat/sessions?cookie_id=shop&remote=false', '/items']:
            with self.subTest(path=path):
                self.assertEqual(self.client.get(path, headers=headers).status_code, 403)
        for path in ['/send-image', '/send-message']:
            for auth in [self.seller, headers]:
                self.assertEqual(self.client.post(path, json={}, headers=auth).status_code, 403)
        self.assertEqual(self.client.get('/items/duplicates', headers=self.seller).status_code, 403)
        self.db.save_cookie('shop', 'synthetic', self.uid)
        manager = mock.Mock()
        manager.get_cookie_status.return_value = True
        with mock.patch.object(self.server.cookie_manager, 'manager', manager), \
             mock.patch.object(self.server, '_build_live_runtime_status', return_value={}):
            # 普通会话的共享选择器仅返回最少信息。
            self.assertEqual(self.client.get('/cookies/details', headers=self.seller).json(),
                             [{'id': 'shop', 'enabled': True, 'remark': ''}])
            self.assign(group, accounts=True)
            response = self.client.get('/cookies/details', headers=headers)
            self.assertEqual(response.status_code, 200)
            row = response.json()[0]
            self.assertEqual((row['id'], row['value'], row['username']), ('shop', '', ''))
            self.assign(group, accounts=True, external=False)
            self.assertEqual(self.client.get('/cookies/details', headers=headers).status_code, 403)

    def test_external_order_count_requires_orders_and_external_but_not_delivery(self):
        token = self.db.create_external_api_token(self.uid, 'count', ['orders:read'])
        headers = {'X-API-Token': token['token']}
        self.db.save_cookie('shop', 'synthetic', self.uid)
        url = '/api/external/orders/count?cookie_id=shop&item_id=item&buyer_id=buyer'
        group = self.create('external', 'orders')
        self.assign(group)
        self.assertEqual(self.client.get(url, headers=headers).json()['order_count'], 0)
        for missing in ('external', 'orders'):
            self.assign(group, **{missing: False})
            self.assertEqual(self.client.get(url, headers=headers).status_code, 403)

    def test_stream_rechecks_member_and_token_before_forwarding(self):
        self.db.save_cookie('shop', 'synthetic', self.uid)
        group = self.create('external', 'chat')
        token = self.db.create_external_api_token(self.uid, 'stream', ['messages:stream'])
        external = dict(user_id=self.uid, auth_type='external_token', external_token_id=token['id'])
        web = dict(user_id=self.uid)
        event = dict(type='chat.message', timestamp=1, cookie_id='shop',
                     data=dict(content='hello', ai_memory='private', extra_json='private'))

        async def check():
            for auth, missing in [(web, 'chat'), (external, 'chat'), (external, 'external'),
                                  (external, 'token')]:
                self.assign(group)
                response = await self.server.stream_chat_messages(
                    mock.Mock(is_disconnected=mock.AsyncMock(return_value=False)), auth)
                stream = response.body_iterator
                self.assertIn('stream.ready', await anext(stream))
                self.server.chat_event_hub.publish(self.uid, event)
                result = await asyncio.wait_for(anext(stream), 2)
                self.assertIn('hello', result)
                if auth is external:
                    self.assertNotIn('private', result)
                self.server.chat_event_hub.publish(self.uid, event)
                if missing == 'token':
                    self.db.revoke_external_api_token(token['id'], self.uid)
                else:
                    self.assign(group, **{missing: False})
                with self.assertRaises(StopAsyncIteration):
                    await asyncio.wait_for(anext(stream), 2)
                self.assertFalse(self.server.chat_event_hub._async_subscribers.get(self.uid))
        asyncio.run(check())

    def test_stream_skips_queued_message_after_account_transfer(self):
        self.db.save_cookie('shop', 'synthetic', self.uid)
        async def check():
            response = await self.server.stream_chat_messages(
                mock.Mock(is_disconnected=mock.AsyncMock(return_value=False)), dict(user_id=self.uid))
            stream = response.body_iterator
            self.assertIn('stream.ready', await anext(stream))
            self.server.chat_event_hub.publish(self.uid, dict(cookie_id='shop', data={'content': 'old'}))
            with self.db.conn as conn:
                conn.execute('UPDATE cookies SET user_id=? WHERE id=?', (self.admin_id, 'shop'))
            with self.assertRaises(StopAsyncIteration):
                await asyncio.wait_for(anext(stream), 2)
        asyncio.run(check())

    def test_card_with_generated_rule_checks_live_delivery_permission_first(self):
        scopes = ['cards:write', 'delivery:write']
        headers = {'X-API-Token': self.db.create_external_api_token(self.uid, 'test', scopes)['token']}
        data = dict(name='模拟卡券', type='text', text_content='模拟内容', generate_delivery_rule=True)
        self.assign(self.initial, delivery=False)
        for auth in [self.seller, headers]:
            self.assertEqual(self.client.post('/cards', json=data, headers=auth).status_code, 403)
        self.assertFalse(self.db.get_all_cards(self.uid))
        self.assign(self.initial)
        self.assertEqual(self.client.post('/cards', json=data, headers=headers).status_code, 200)
        self.assertEqual(len(self.db.get_all_cards(self.uid)), 1)

    def test_chat_memory_requires_both_features_and_ownership(self):
        from utils import ai_memory
        self.db.save_cookie('shop','synthetic',self.uid)
        ai_memory.preview(self.db,'shop','chat',{'current':'模拟聊天'})
        url = '/api/chat/ai-memory?cookie_id=shop&chat_id=chat'
        for method in (self.client.get,self.client.delete):
            self.assertEqual(method(url).status_code,401)
            self.assertEqual(method(url,headers=self.admin).status_code,403)
            for missing in ('ai','chat'):
                self.assign(self.initial,**{missing:False})
                self.assertEqual(method(url,headers=self.seller).status_code,403)
        self.assign(self.initial)
        res = self.client.get(url,headers=self.seller)
        self.assertEqual(res.headers['cache-control'],'no-store')
        self.assertEqual(res.json()['context']['current'],'模拟聊天')
        self.assertEqual(self.client.delete(url,headers=self.seller).status_code,200)
        self.assertIsNone(self.client.get(url,headers=self.seller).json()['context'])

    def test_browser_clear_at_first_available_instant(self):
        from playwright.sync_api import sync_playwright
        from utils import ai_memory
        self.db.save_cookie('shop', 'synthetic', self.uid)
        ai_memory.preview(self.db, 'shop', 'chat', dict(current='模拟对话', history=[], summary=[], time=1))
        static = self.root / 'static'
        html = (static / 'index.html').read_text(encoding='utf8')
        panel = html[html.index('<div class="modal fade" id="memoryPreview"'):html.index('<!-- AI回复配置模态框 -->')]
        shell = """<!doctype html><meta charset="utf-8">
            <link rel="stylesheet" href="/bootstrap.min.css">
            <div id="memoryOptions"></div><input id="memory-enabled"><div id="aiReplyConfigModal"></div>
            <script>const chatCurrentChatId='chat', chatCurrentCookieId='shop', apiBase='';
                const getAuthToken=()=>'seller', showToast=()=>{};</script>
            <script src="/bootstrap.bundle.min.js"></script><script src="/ai-memory.js"></script>"""

        def route_handler(route):
            req = route.request
            path = req.url.removeprefix('http://memory.test')
            if path == '/':
                return route.fulfill(content_type='text/html', body=shell + panel)
            if path in ('/bootstrap.bundle.min.js','/bootstrap.min.css'):
                return route.fulfill(path=static / 'lib/bootstrap' / path[1:])
            if path == '/ai-memory.js':
                return route.fulfill(path=static / 'js/ai-memory.js')
            if not path.startswith('/api/chat/ai-memory?'):
                return route.fulfill(status=404)
            res = self.client.request(req.method, path, headers={'Authorization': req.headers['authorization']})
            route.fulfill(status=res.status_code, content_type='application/json', body=res.text)

        with sync_playwright() as pw:
            if not Path(pw.chromium.executable_path).is_file():
                self.skipTest('Chromium not installed')
            browser = pw.chromium.launch(headless=True, args=['--no-sandbox'])
            page = browser.new_page(viewport={'width':360, 'height':780})
            page.set_default_timeout(5500)
            page.route('**/*', route_handler)
            page.on('dialog',lambda d: d.accept())
            page.goto('http://memory.test/')
            shown, content = page.evaluate("""async () => {
                let shown = false;
                memoryPreview.addEventListener('shown.bs.modal', () => shown = true);
                await aiMemory.inspect();
                const state = [shown, memoryContent.textContent];
                memoryClear.click();
                return state;
            }""")
            self.assertTrue(shown)
            self.assertIn('模拟对话', content)
            page.wait_for_selector('#memoryPreview', state='hidden')
            self.assertIsNone(ai_memory.preview(self.db,'shop','chat'))
            self.assertEqual(page.text_content('#memoryContent'), '')
            page.wait_for_function("() => !document.body.classList.contains('modal-open')")
            page.evaluate('aiMemory.inspect()')
            page.wait_for_selector('#memoryClear:enabled')
            self.assertIn('暂无最近的模型请求', page.text_content('#memoryContent'))
            browser.close()

    def test_about_requires_builtin_admin(self):
        for path in ('/admin', '/static/index.html'):
            response = self.client.get(path)
            self.assertEqual(response.status_code, 200)
            self.assertNotIn('about-donate-card', response.text)
        self.assertEqual(self.client.get('/admin/about').status_code, 401)
        for promoted in (False, True):
            self.db.update_user_admin_status(self.uid, promoted)
            info = self.client.get('/verify', headers=self.seller).json()
            self.assertEqual(info['is_admin'], promoted)
            self.assertFalse(info['is_super_admin'])
            self.assertEqual(self.client.get('/admin/about', headers=self.seller).status_code, 403)
        self.assertTrue(self.client.get('/verify', headers=self.admin).json()['is_super_admin'])
        response = self.client.get('/admin/about', headers=self.admin)
        self.assertEqual(response.status_code, 200)
        self.assertIn('no-store', response.headers['cache-control'])
        self.assertIn('关于本项目', response.text)
        self.assertEqual(response.text.count('data:image/png;base64,'), 2)

    def test_browser_about_menu_and_shortcut_follow_identity(self):
        import re
        from playwright.sync_api import sync_playwright
        from utils.static_assets import get_bundled_app_css
        static = self.root / 'static'
        html = (static / 'index.html').read_text(encoding='utf8')
        html = re.sub(r'<script\s+src=[^>]*></script>|<link\b[^>]*>', '', html, flags=re.S)
        hits = []

        def handle(route):
            path = route.request.url.removeprefix('http://access.test')
            if path == '/':
                return route.fulfill(content_type='text/html', body=html)
            if path == '/admin/about':
                hits.append(path)
                res = self.client.get(path, headers={'Authorization': route.request.headers.get('authorization', '')})
                return route.fulfill(status=res.status_code, content_type='text/html', body=res.text)
            return route.fulfill(status=404)

        with sync_playwright() as pw:
            browser = pw.chromium.launch(headless=True, args=['--no-sandbox'])
            for auth, promoted, allowed in [(self.seller, False, False), (self.seller, True, False),
                                            (self.admin, False, True)]:
                self.db.update_user_admin_status(self.uid, promoted)
                info = self.client.get('/verify', headers=auth).json()
                page = browser.new_page()
                page.set_default_timeout(5000)
                page.route('**/*', handle)
                page.goto('http://access.test/')
                page.add_style_tag(path=static / 'lib/bootstrap/bootstrap.min.css')
                page.add_style_tag(content=get_bundled_app_css(static).content.decode('utf8'))
                page.add_script_tag(path=static / 'lib/bootstrap/bootstrap.bundle.min.js')
                page.add_script_tag(path=static / 'js/app.js')
                page.add_script_tag(path=static / 'js/user-permissions.js')
                menu = page.locator('#sidebar [data-menu-id="about"]')
                shortcut = page.locator('.sponsor-pill')
                self.assertTrue(menu.is_hidden() and shortcut.is_hidden())
                self.assertFalse(page.evaluate("accessCanOpen('about')"))
                page.evaluate("""info => {
                    localStorage.setItem('auth_token', info.username);
                    showToast = () => {};
                    syncAccessMenu(info);
                    menuSettings = {about: true};
                    menuOrder = ['about', 'dashboard'];
                    applyMenuSettings();
                    initMenuManagement();
                }""", info)
                for reset in (False, True):
                    if reset:
                        page.evaluate('menuSettings = {}; menuOrder = []; applyMenuSettings(); initMenuManagement()')
                    self.assertEqual(menu.is_visible(), allowed)
                    self.assertEqual(shortcut.is_visible(), allowed)
                    self.assertEqual(page.locator('#menu-about').count(), int(allowed))
                    self.assertTrue(page.locator('#sidebar [data-menu-id="system-settings"]').is_visible())
                if allowed:
                    menu.locator('a').click()
                    page.locator('#about-section.active .about-donate-card').wait_for()
                else:
                    page.evaluate("showSection('about')")
                    self.assertTrue(page.locator('#about-section').is_hidden())
                    self.assertTrue(page.locator('#dashboard-section').is_visible())
                page.close()
            browser.close()
        self.assertEqual(hits, ['/admin/about'])

    def test_browser_group_editor_and_override(self):
        from playwright.sync_api import sync_playwright
        static = self.root / 'static'
        html = (static / 'index.html').read_text(encoding='utf8')
        panel = html[html.index('<!-- 用户管理内容 -->'):html.index('<!-- 数据管理内容 -->')]
        modal = html[html.index('<div class="modal fade" id="accessEditor"'):html.index('<!-- JS依赖 -->')]

        def route_handler(route):
            req = route.request
            path = req.url.removeprefix('http://access.test')
            if path == '/':
                return route.fulfill(content_type='text/html', body=panel + modal)
            if not path.startswith('/admin/'):
                return route.fulfill(status=404)
            res = self.client.request(req.method, path, headers={
                'Authorization': req.headers.get('authorization', ''), 'Content-Type': 'application/json'
            }, content=req.post_data)
            route.fulfill(status=res.status_code, content_type='application/json', body=res.text)

        with sync_playwright() as pw:
            if not Path(pw.chromium.executable_path).is_file():
                self.skipTest('Chromium not installed')
            browser = pw.chromium.launch(headless=True, args=['--no-sandbox'])
            page = browser.new_page()
            page.set_default_timeout(5500)
            page.route('**/*', route_handler)
            page.goto('http://access.test/')
            page.add_style_tag(path=static / 'lib/bootstrap/bootstrap.min.css')
            from utils.static_assets import get_bundled_app_css
            page.add_style_tag(content=get_bundled_app_css(static).content.decode('utf8'))
            page.evaluate("document.querySelector('#user-management-section').classList.add('active')")
            page.add_script_tag(path=static / 'lib/bootstrap/bootstrap.bundle.min.js')
            page.add_script_tag(path=static / 'js/app.js')
            page.add_script_tag(path=static / 'js/user-permissions.js')
            self.assertTrue(page.evaluate("""async () => {
                localStorage.setItem('auth_token','admin');
                showToast = () => {};
                return await loadUsers();
            }"""))
            with self.db.conn:
                self.db.conn.execute('UPDATE users SET username=?, email=? WHERE id=?',
                                     ('示例 <b>卖家</b>', 'test<em>文本</em>@example.invalid', self.uid))
            self.assertTrue(page.evaluate('loadUsers()'))
            card = page.locator(f'[data-user="{self.uid}"]')
            self.assertIn('<b>卖家</b>', card.inner_text())
            self.assertIn('<em>文本</em>', card.inner_text())
            self.assertEqual(card.locator('b,em,[onclick]').count(), 0)
            self.assertEqual(card.locator('[data-admin],[data-delete-user]').count(), 2)
            for selector in ('#defaultAccessGroup', '#accessFilter'):
                control = page.locator(selector)
                self.assertGreaterEqual(control.evaluate("e => parseFloat(getComputedStyle(e).paddingRight)"), 36)
                page.set_viewport_size({'width': 360, 'height': 780})
                fits = control.evaluate("""e => {
                    const longName = new Option('长用户组名称'.repeat(6), 'test', false, true);
                    e.add(longName);
                    const fits = e.offsetWidth <= e.parentElement.clientWidth &&
                        getComputedStyle(e).textOverflow === 'ellipsis';
                    longName.remove();
                    e.selectedIndex = 0;
                    return fits;
                }""")
                self.assertTrue(fits, selector)
                page.set_viewport_size({'width': 1280, 'height': 800})
            page.click('#newAccessGroup')
            page.fill('#groupName', '浏览组')
            page.check('#perm-orders')
            page.click('#saveAccess')
            page.locator('.group-title', has_text='浏览组').wait_for()
            page.select_option('#defaultAccessGroup', label='浏览组')
            page.click('#saveAccessDefault')
            page.wait_for_function("() => document.querySelector('.group-title').textContent === '浏览组'")
            page.locator('[data-member]').click()
            self.assertGreaterEqual(page.locator('#memberGroup').evaluate(
                "e => parseFloat(getComputedStyle(e).paddingRight)"), 36)
            page.select_option('#memberGroup', label='浏览组')
            page.select_option('#perm-orders', value='deny')
            page.select_option('#perm-reply', value='allow')
            self.assertIn('个人禁止', page.inner_text('#effective-orders'))
            page.set_viewport_size({'width': 390, 'height': 780})
            self.assertTrue(page.evaluate("() => accessEditor.scrollWidth <= accessEditor.clientWidth"))
            page.click('#saveAccess')
            page.get_by_text('已开通 1 项 · 个人设置 2 项').wait_for()
            self.assertEqual(self.db.access.profile(self.uid)['permissions'], ['reply'])
            browser.close()
