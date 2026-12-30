"""系统设置鉴权、全局日志权限与 Cookie 日志脱敏回归测试。

覆盖：
- GHSA-vqf8-8frc-9xq8 / GHSA-v5pq-m5c9-c3pv（全局系统设置越权读写与 SMTP 密码泄露）
- GHSA-75f8-x9m2-jr2f（普通用户读取/清空全局日志）
- GHSA-p8rj-7wjg-v5q2（自动密码登录与扫码刷新在 INFO 日志输出明文 Cookie）
"""

import asyncio
from contextlib import ExitStack, chdir
import importlib
import os
from pathlib import Path
import secrets
import sys
import tempfile
import time
from types import SimpleNamespace
import unittest
from unittest import mock

from cryptography.fernet import Fernet
from fastapi.testclient import TestClient
from loguru import logger


class BatchOneSecurityTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.resources = ExitStack()
        cls.addClassCleanup(cls.resources.close)
        cls.temp_dir = cls.resources.enter_context(tempfile.TemporaryDirectory())
        cls.repo_root = Path(__file__).resolve().parents[1]
        cls.resources.enter_context(mock.patch.object(sys, 'path', [str(cls.repo_root), *sys.path]))
        cls.resources.enter_context(chdir(cls.temp_dir))
        cls.resources.enter_context(mock.patch.dict(os.environ, {
            'DB_PATH': str(Path(cls.temp_dir) / 'batch1-security-base.db'),
            'SECRET_ENCRYPTION_KEY': Fernet.generate_key().decode(),
            'SQL_LOG_ENABLED': 'false',
        }))
        cls.resources.enter_context(mock.patch.object(logger, '_log'))
        cls.resources.enter_context(mock.patch('file_log_collector.setup_file_logging'))
        cls.resources.enter_context(mock.patch('utils.node_runtime.configure_playwright_node'))

        db_was_loaded = 'db_manager' in sys.modules
        cls.db_module = importlib.import_module('db_manager')
        if not db_was_loaded:
            cls.resources.callback(cls.db_module.db_manager.close)
        cls.server = importlib.import_module('reply_server')

    def setUp(self):
        self.db_path = str(Path(self.temp_dir) / f'case-{secrets.token_hex(6)}.db')
        self.db = self.db_module.DBManager(self.db_path)
        self.addCleanup(self.db.close)
        self.enterContext(mock.patch.object(self.db_module, 'db_manager', self.db))
        self.enterContext(mock.patch.object(self.server, 'db_manager', self.db))

        self.client = TestClient(self.server.app)
        self.addCleanup(self.client.close)

        self.assertTrue(self.db.create_user('regular_user', 'regular@example.invalid', 'RegularPass!123'))
        self.admin_id = self.db.get_user_by_username('admin')['id']
        self.regular_id = self.db.get_user_by_username('regular_user')['id']

        self.tokens = {name: secrets.token_urlsafe(32) for name in ('regular', 'admin')}
        sessions = {
            self.tokens['regular']: {
                'user_id': self.regular_id,
                'username': 'regular_user',
                'is_admin': False,
                'timestamp': time.time(),
            },
            self.tokens['admin']: {
                'user_id': self.admin_id,
                'username': 'admin',
                'is_admin': True,
                'timestamp': time.time(),
            },
        }
        self.enterContext(mock.patch.object(self.server, 'SESSION_TOKENS', sessions))

        # 写入敏感系统设置用于检测泄露与防篡改
        self.db.set_system_setting('smtp_server', 'smtp.example.invalid')
        self.db.set_system_setting('smtp_user', 'mailer@example.invalid')
        self.db.set_system_setting('smtp_password', 'SUPER-SECRET-SMTP-AUTH-CODE')
        self.db.set_system_setting('verification_email_api_url', 'https://trusted.example.invalid/mail')
        self.db.set_system_setting('qq_reply_secret_key', secrets.token_urlsafe(24))
        self.db.set_system_setting('message_debounce_delay', '4')

    def headers(self, user='regular'):
        return {'Authorization': f'Bearer {self.tokens[user]}'}

    # ---------- 系统设置读写鉴权（GHSA-vqf8-8frc-9xq8 / GHSA-v5pq-m5c9-c3pv） ----------

    def test_system_settings_get_hides_sensitive_keys_from_non_admin_and_masks_smtp_password_for_admin(self):
        self.assertEqual(self.client.get('/system-settings').status_code, 401)

        regular_resp = self.client.get('/system-settings', headers=self.headers('regular'))
        self.assertEqual(regular_resp.status_code, 200)
        regular_data = regular_resp.json()
        self.assertEqual(regular_data.get('message_debounce_delay'), '4')
        self.assertIn('theme_color', regular_data)
        for forbidden_key in (
            'smtp_password',
            'smtp_server',
            'smtp_user',
            'verification_email_api_url',
            'qq_notification_api_url',
            'auto_comment_api_url',
            'qq_reply_secret_key',
            'admin_password_hash',
            'db_version',
        ):
            self.assertNotIn(forbidden_key, regular_data)
        self.assertNotIn('SUPER-SECRET-SMTP-AUTH-CODE', str(regular_data))

        admin_resp = self.client.get('/system-settings', headers=self.headers('admin'))
        self.assertEqual(admin_resp.status_code, 200)
        admin_data = admin_resp.json()
        self.assertNotIn('admin_password_hash', admin_data)
        self.assertEqual(admin_data.get('smtp_password'), '')
        self.assertEqual(admin_data.get('smtp_password_configured'), 'true')
        self.assertEqual(admin_data.get('smtp_server'), 'smtp.example.invalid')
        self.assertNotIn('SUPER-SECRET-SMTP-AUTH-CODE', str(admin_data))

        # 清空 SMTP 密码后 configured 标记应变为 false
        self.db.set_system_setting('smtp_password', '')
        admin_resp_after = self.client.get('/system-settings', headers=self.headers('admin'))
        self.assertEqual(admin_resp_after.json().get('smtp_password_configured'), 'false')

    def smtp_form(self):
        return {
            'smtp_server': 'smtp.qq.com', 'smtp_port': '465',
            'smtp_user': 'sender@example.invalid', 'smtp_password': 'test-only-code',
            'smtp_from': '闲鱼服务', 'smtp_use_tls': 'false', 'smtp_use_ssl': 'true',
        }

    def test_smtp_form_is_admin_only_and_atomic(self):
        data = self.smtp_form()
        self.db.set_system_setting('smtp_password', '')
        original = self.db.get_all_system_settings()

        def save(headers, **changes):
            return self.client.put('/system-settings/smtp', headers=headers, json={**data, **changes})

        self.assertEqual(save({}).status_code, 401)
        self.assertEqual(save(self.headers('regular')).status_code, 403)
        admin = self.headers('admin')
        self.assertEqual(save(admin, smtp_password='').status_code, 400)
        self.assertEqual(save(admin, smtp_port='65536').status_code, 400)
        self.assertEqual(save(admin, smtp_use_tls='true').status_code, 400)
        self.assertEqual(save(admin, registration_enabled='true').status_code, 422)
        self.assertEqual(self.db.get_all_system_settings(), original)
        self.db.conn.execute("""
            CREATE TRIGGER fail_last_field BEFORE UPDATE ON system_settings
            WHEN NEW.key = 'smtp_use_ssl' BEGIN SELECT RAISE(ABORT, 'test failure'); END
        """)
        result = save(admin)
        self.assertEqual(result.status_code, 500)
        self.assertNotIn(data['smtp_password'], result.text)
        self.assertEqual(self.db.get_all_system_settings(), original)

    def test_smtp_save_reload_blank_secret_and_display_name(self):
        from email import message_from_string, policy

        data = self.smtp_form()
        admin = self.headers('admin')
        for password in (data['smtp_password'], ''):
            result = self.client.put('/system-settings/smtp', headers=admin, json={**data, 'smtp_password': password})
            self.assertEqual(result.status_code, 200)
            self.assertNotIn(data['smtp_password'], result.text)
            self.assertEqual({k: self.db.get_system_setting(k) for k in data}, data)
            stored, = self.db.conn.execute("SELECT value FROM system_settings WHERE key='smtp_password'").fetchone()
            self.assertNotEqual(stored, data['smtp_password'])
            self.assertEqual(self.db._decrypt_secret(stored), data['smtp_password'])
        loaded = self.client.get('/system-settings', headers=admin)
        self.assertEqual(loaded.json()['smtp_password_configured'], 'true')
        self.assertEqual(loaded.json()['smtp_password'], '')
        self.assertNotIn(data['smtp_password'], loaded.text)

        self.enterContext(mock.patch('utils.outbound_guard.socket.getaddrinfo',
                                     return_value=[(2, 1, 6, '', ('93.184.216.34', 465))]))
        with mock.patch('smtplib.SMTP_SSL') as ssl, mock.patch('smtplib.SMTP') as plain, \
                mock.patch.object(self.db, '_send_email_via_api', return_value=False):
            self.assertTrue(asyncio.run(self.db.send_verification_email('to@example.invalid', '123456')))
            ssl.assert_called_once_with(data['smtp_server'], 465, context=mock.ANY, timeout=30)
            self.assertTrue(ssl.call_args.kwargs['context'].check_hostname)
            plain.assert_not_called()
            ssl.return_value.starttls.assert_not_called()
            ssl.return_value.login.assert_called_once_with(data['smtp_user'], data['smtp_password'])
            message = message_from_string(ssl.return_value.sendmail.call_args.args[2], policy=policy.default)
            self.assertEqual(message['From'].addresses[0].display_name, data['smtp_from'])
            self.assertEqual(message['From'].addresses[0].addr_spec, data['smtp_user'])

    def test_smtp_browser_retries_after_login_without_persisting_secret(self):
        from playwright.sync_api import sync_playwright

        self.db.set_system_setting('smtp_password', '')
        data = self.smtp_form()
        puts = []

        def respond(route):
            req = route.request
            path = req.url.removeprefix('http://smtp.test')
            if path == '/':
                return route.fulfill(content_type='text/html', body='<div id="outgoing-configs"></div>')
            if path not in ('/system-settings', '/system-settings/smtp'):
                return route.fulfill(status=404)
            response = self.client.request(req.method, path, headers={
                'Authorization': req.headers.get('authorization', ''),
                'Content-Type': 'application/json',
            }, content=req.post_data)
            if req.method == 'PUT':
                puts.append(response.status_code)
            route.fulfill(status=response.status_code, content_type='application/json', body=response.text)

        with sync_playwright() as pw:
            if not Path(pw.chromium.executable_path).is_file():
                self.skipTest('Install Playwright Chromium to run browser regressions')
            browser = pw.chromium.launch(headless=True, args=['--no-sandbox'])
            page = browser.new_page()
            page.set_default_timeout(5000)
            page.route('**/*', respond)
            page.goto('http://smtp.test/')
            page.add_script_tag(path=self.repo_root / 'static/js/app.js')
            set_token = "token => localStorage.setItem('auth_token', token)"
            page.evaluate(set_token, self.tokens['admin'])
            page.evaluate("async () => { showToast = msg => window.lastToast = msg; await loadOutgoingConfigs() }")
            for key, value in data.items():
                field = page.locator('#' + key)
                if key.startswith('smtp_use_'):
                    field.select_option(value)
                else:
                    field.fill(value)

            page.evaluate(set_token, 'expired-session')
            button = page.locator('#smtp-config-form button')
            button.click()
            page.locator('[data-smtp-login] a[href="/login.html"][target="_blank"]').wait_for()
            self.assertEqual(page.input_value('#smtp_password'), data['smtp_password'])
            self.assertNotIn(data['smtp_password'], page.evaluate('JSON.stringify([localStorage, sessionStorage])'))
            self.assertEqual(self.db.get_system_setting('smtp_password'), '')
            page.evaluate(set_token, self.tokens['admin'])
            button.click()
            page.wait_for_selector('#smtp_password:not([required])')
            self.assertEqual(puts, [401, 200])
            self.assertEqual(page.input_value('#smtp_password'), '')
            self.assertEqual(page.input_value('#smtp_from'), data['smtp_from'])
            self.assertEqual(page.evaluate('window.lastToast'), 'SMTP 配置已保存')
            self.assertEqual({k: self.db.get_system_setting(k) for k in data}, data)
            stored, = self.db.conn.execute("SELECT value FROM system_settings WHERE key='smtp_password'").fetchone()
            self.assertNotEqual(stored, data['smtp_password'])
            self.assertEqual(self.db._decrypt_secret(stored), data['smtp_password'])
            browser.close()

    def test_non_admin_cannot_modify_any_global_system_setting(self):
        attempts = [
            ('verification_email_api_url', 'http://127.0.0.1:7777/capture'),
            ('smtp_password', ''),
            ('registration_enabled', 'false'),
            ('login_captcha_enabled', 'false'),
            ('auto_comment_api_url', 'https://attacker.example.invalid/steal'),
            ('message_debounce_delay', '10'),
            ('theme_color', 'red'),
            ('arbitrary_new_key', 'evil'),
        ]
        for key, value in attempts:
            with self.subTest(key=key):
                self.assertEqual(
                    self.client.put(f'/system-settings/{key}', json={'value': value}).status_code,
                    401,
                )
                resp = self.client.put(
                    f'/system-settings/{key}',
                    headers=self.headers('regular'),
                    json={'value': value},
                )
                self.assertEqual(resp.status_code, 403)

        # 确认数据库敏感配置未被篡改
        self.assertEqual(self.db.get_system_setting('verification_email_api_url'), 'https://trusted.example.invalid/mail')
        self.assertEqual(self.db.get_system_setting('smtp_password'), 'SUPER-SECRET-SMTP-AUTH-CODE')
        self.assertEqual(self.db.get_system_setting('message_debounce_delay'), '4')
        self.assertIsNone(self.db.get_system_setting('arbitrary_new_key'))

    def test_admin_system_settings_enforce_key_allowlist_and_value_validation(self):
        # 未知 key 与敏感内部 key 均被拒绝
        for bad_key in ('admin_password_hash', 'db_version', 'arbitrary_key'):
            resp = self.client.put(
                f'/system-settings/{bad_key}',
                headers=self.headers('admin'),
                json={'value': '123'},
            )
            self.assertEqual(resp.status_code, 400)

        # 非法 URL 协议、非法端口、非法防抖延迟、非法布尔值均被拒绝
        bad_values = [
            ('verification_email_api_url', 'file:///etc/passwd'),
            ('verification_email_api_url', 'javascript:alert(1)'),
            ('verification_email_api_url', 'https://example.com/\r\nX-Injected: 1'),
            ('qq_notification_api_url', 'not-a-url'),
            ('smtp_port', '99999'),
            ('smtp_port', 'abc'),
            ('message_debounce_delay', '0'),
            ('message_debounce_delay', '999'),
            ('registration_enabled', 'maybe'),
            ('auto_red_flower_interval_seconds', '5'),
        ]
        for key, value in bad_values:
            with self.subTest(key=key, value=value):
                resp = self.client.put(
                    f'/system-settings/{key}',
                    headers=self.headers('admin'),
                    json={'value': value},
                )
                self.assertEqual(resp.status_code, 400)

        # 合法管理员更新（含置空禁用外发 API）应成功
        valid_updates = [
            ('verification_email_api_url', 'https://mail.example.invalid/send', 'https://mail.example.invalid/send'),
            ('verification_email_api_url', '', ''),
            ('smtp_port', '465', '465'),
            ('message_debounce_delay', '5', '5'),
            ('registration_enabled', 'false', 'false'),
            ('smtp_password', 'NEW-SMTP-SECRET', 'NEW-SMTP-SECRET'),
        ]
        for key, value, expected in valid_updates:
            with self.subTest(valid_key=key, value=value):
                resp = self.client.put(
                    f'/system-settings/{key}',
                    headers=self.headers('admin'),
                    json={'value': value},
                )
                self.assertEqual(resp.status_code, 200)
                self.assertEqual(self.db.get_system_setting(key), expected)

    # ---------- 全局日志路由管理员鉴权（GHSA-75f8-x9m2-jr2f） ----------

    def test_global_logs_endpoints_require_admin(self):
        fake_collector = SimpleNamespace(
            get_logs=mock.Mock(return_value=[{'level': 'INFO', 'message': 'tenant secret activity'}]),
            get_stats=mock.Mock(return_value={'total': 1}),
            clear_logs=mock.Mock(),
        )
        with mock.patch.object(self.server, 'get_file_log_collector', return_value=fake_collector):
            for method, path in (('get', '/logs'), ('get', '/logs/stats'), ('post', '/logs/clear')):
                with self.subTest(role='anonymous', path=path):
                    self.assertEqual(getattr(self.client, method)(path).status_code, 401)
                with self.subTest(role='regular', path=path):
                    self.assertEqual(
                        getattr(self.client, method)(path, headers=self.headers('regular')).status_code,
                        403,
                    )

            fake_collector.get_logs.assert_not_called()
            fake_collector.get_stats.assert_not_called()
            fake_collector.clear_logs.assert_not_called()

            # 管理员可正常访问
            resp_logs = self.client.get('/logs', headers=self.headers('admin'))
            self.assertEqual(resp_logs.status_code, 200)
            self.assertTrue(resp_logs.json()['success'])
            resp_stats = self.client.get('/logs/stats', headers=self.headers('admin'))
            self.assertEqual(resp_stats.status_code, 200)
            self.assertTrue(resp_stats.json()['success'])
            resp_clear = self.client.post('/logs/clear', headers=self.headers('admin'))
            self.assertEqual(resp_clear.status_code, 200)
            self.assertTrue(resp_clear.json()['success'])
            fake_collector.clear_logs.assert_called_once()

    # ---------- 自动密码登录与扫码刷新日志脱敏（GHSA-p8rj-7wjg-v5q2） ----------

    def test_password_login_refresh_never_logs_plaintext_cookie_values(self):
        xianyu_module = importlib.import_module('XianyuAutoAsync')
        live = object.__new__(xianyu_module.XianyuLive)
        live.cookie_id = 'test_shop_01'
        live.cookies_str = 'unb=10001'
        live.cookies = {'unb': '10001'}
        live.myid = '10001'
        live.current_token = ''
        live.last_token_refresh_time = 0
        live.last_message_time = 0
        live.send_token_refresh_notification = mock.AsyncMock()
        live._clear_account_pause_state = mock.AsyncMock()
        live._update_cookies_and_restart = mock.AsyncMock(return_value=True)
        live._create_risk_log = mock.Mock(return_value=None)
        live._update_risk_log = mock.Mock()
        live._get_night_mode_settings = mock.Mock(return_value={'enabled': False, 'start_hour': 1, 'end_hour': 6})

        short_secret = 'SHORT_COOKIE2_SECRET_999'
        long_secret = 'LONG_SGCOOKIE_SECRET_' + 'Z' * 48 + '_TAIL_888'
        fake_cookies = {
            'unb': '2200123456789',
            'cookie2': short_secret,
            'sgcookie': long_secret,
            '_m_h5_tk': 'H5TK_SECRET_VALUE_777_1796000000',
            '_m_h5_tk_enc': 'H5TK_ENC_SECRET_666',
        }

        class FakeSlider:
            def __init__(self, *args, **kwargs):
                self.last_login_error = ''

            def login_with_password_playwright(self, *args, **kwargs):
                return fake_cookies

            async def _run_sync_method_on_fresh_thread(self, fn, *args, **kwargs):
                return fn(*args, **kwargs)

        fake_slider_module = SimpleNamespace(XianyuSliderStealth=FakeSlider)
        fake_db = SimpleNamespace(
            get_cookie_details=mock.Mock(return_value={
                'cookie_value': 'unb=10001',
                'username': '13800000000',
                'password': 'fake-login-pass',
                'show_browser': 0,
            }),
            update_cookie_account_info=mock.Mock(return_value=True),
            save_cookie_status=mock.Mock(),
            add_risk_control_log=mock.Mock(),
        )

        logged_messages = []

        def capture_log(level, _from_decorator, _options, message, *args, **kwargs):
            text = str(message)
            if args:
                try:
                    text = text.format(*args, **kwargs)
                except Exception:
                    pass
            logged_messages.append(text)

        with mock.patch.object(xianyu_module.logger, '_log', side_effect=capture_log), \
             mock.patch.object(xianyu_module, 'db_manager', fake_db), \
             mock.patch.object(xianyu_module, 'log_captcha_event'), \
             mock.patch.dict(sys.modules, {'utils.xianyu_slider_stealth': fake_slider_module}), \
             mock.patch.dict(xianyu_module.XianyuLive._last_password_login_time, {}, clear=True), \
             mock.patch.dict(xianyu_module.XianyuLive._password_login_failure_backoff, {}, clear=True), \
             mock.patch.dict(xianyu_module.XianyuLive._auth_recovery_locks, {}, clear=True):
            result = asyncio.run(live._try_password_login_refresh())

        self.assertTrue(result)
        joined_logs = '\n'.join(logged_messages)
        self.assertIn('Cookie字段数: 5', joined_logs)
        self.assertNotIn('Cookie内容:', joined_logs)
        for secret in (short_secret, long_secret, 'H5TK_SECRET_VALUE_777', 'H5TK_ENC_SECRET_666'):
            self.assertNotIn(secret, joined_logs)

    def test_no_plaintext_cookie_dump_patterns_remain_in_source_files(self):
        checks = [
            (self.repo_root / 'XianyuAutoAsync.py', 'Cookie内容: {result}'),
            (self.repo_root / 'utils' / 'xianyu_slider_stealth.py', '完整Cookie内容:'),
            (self.repo_root / 'utils' / 'xianyu_slider_stealth.py', 'Cookie字符串格式:'),
            (self.repo_root / 'utils' / 'xianyu_slider_stealth.py', 'x5相关cookie已获取: {cookie_name} = {cookie_value}'),
            (self.repo_root / 'utils' / 'slider_patch.py', 'logger.info(f"Cookie字符串:" + cookie_str)'),
        ]
        for path, forbidden in checks:
            content = path.read_text(encoding='utf-8')
            self.assertNotIn(forbidden, content, msg=f'{path.name} 仍存在明文 Cookie 日志打印: {forbidden}')


if __name__ == '__main__':
    unittest.main()
