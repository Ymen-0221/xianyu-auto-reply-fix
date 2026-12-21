"""Offline tests for account login feedback. No real platform or saved account is used."""
from pathlib import Path
from types import SimpleNamespace
import time
import unittest
from unittest import mock
from urllib.parse import urlsplit

from fastapi.testclient import TestClient

import reply_server as server
from utils.static_assets import inject_admin_asset_versions


class PasswordLoginFeedbackTests(unittest.TestCase):
    def setUp(self):
        self.client = TestClient(server.app)
        self.addCleanup(self.client.close)
        self.user = server.db_manager.get_user_by_username('admin')['id']
        self.headers = {'Authorization': 'Bearer demo'}
        self.enterContext(mock.patch.object(server, 'SESSION_TOKENS', {
            'demo': dict(username='admin', user_id=self.user, is_admin=True, timestamp=time.time())
        }))
        self.session = dict(user_id=self.user, status='processing', timestamp=time.time(),
                            account_id='demo', completed_at=None)
        self.enterContext(mock.patch.object(server, 'password_login_sessions', {'run': self.session}))
        self.enterContext(mock.patch.object(server, '_update_session_risk_log'))
        self.enterContext(mock.patch.object(server, '_close_password_login_pending_verification_risk_logs'))

    def check(self):
        r = self.client.get('/password-login/check/run', headers=self.headers)
        self.assertEqual(r.status_code, 200)
        return r.json()

    def cancel(self):
        return self.client.post('/password-login/cancel/run', headers=self.headers).json()

    def test_waiting_phases_only_while_manual_verification_is_active(self):
        self.assertEqual(self.check()['phase'], 'starting')
        worker = SimpleNamespace(manual_verification_deadline=None)
        self.session.update(slider_instance=worker)
        self.assertEqual(self.check()['phase'], 'waiting')
        worker.manual_verification_deadline = time.time() + 180
        result = self.check()
        self.assertEqual(result['phase'], 'manual_verification')
        self.assertTrue(175 <= result['remaining_seconds'] <= 180)
        self.assertIn('扫码登录', result['message'])
        self.session.update(status='verification_required', screenshot_path='demo.png')
        self.assertNotIn('screenshot_path', self.check())
        worker.manual_verification_deadline = time.time() - 1
        self.assertEqual(self.check()['status'], 'verification_required')
        self.session.update(status='failed', error='身份验证页面已失效，请重新发起验证')
        self.assertIn('失效', self.check()['message'])

    def test_terminal_failure_reasons_redact_internal_details(self):
        for detail, hint in [('用户名或密码错误', '密码错误'), ('账号已有认证恢复流程进行中', '已有登录'),
                             ('等待滑块验证', '安全验证'), ('unknown', '未能完成'),
                             ('保存账号信息失败', '保存失败'), ('timeout', '超时')]:
            self.session.update(status='failed', error=detail + ' private-text')
            data = self.check()
            self.assertIn(hint, data['message'])
            self.assertNotIn('private-text', str(data))
        self.session.update(status='invalid')
        self.assertEqual(self.check()['status'], 'error')

    def test_cancel_wins_and_prevents_late_save_or_failure(self):
        close = mock.Mock()
        self.session.update(slider_instance=SimpleNamespace(close_browser=close))
        self.session['user_id'] = self.user + 10
        self.assertEqual(self.cancel()['status'], 'forbidden')
        close.assert_not_called()
        self.session['user_id'] = self.user
        self.assertEqual(self.cancel()['status'], 'cancelled')
        self.assertFalse(server._set_password_login_session_status('run', 'processing', phase='saving'))
        self.assertFalse(server._set_password_login_session_status('run', 'verification_required'))
        self.assertFalse(server._finalize_password_login_session_failure('run', 'late error'))
        self.assertEqual(self.cancel()['status'], 'cancelled')
        self.assertEqual(self.check()['status'], 'cancelled')
        close.assert_called_once()

    def test_saving_wins_and_cancellation_is_not_claimed(self):
        self.assertTrue(server._set_password_login_session_status('run', 'processing', phase='saving'))
        self.assertEqual(self.check()['phase'], 'saving')
        self.assertFalse(self.cancel()['success'])
        self.assertTrue(server._set_password_login_session_status('run', 'success'))
        self.assertEqual(self.cancel()['status'], 'success')
        self.assertEqual(self.check()['status'], 'success')

    def test_browser_feedback(self):
        from playwright.sync_api import sync_playwright, expect

        static = Path(__file__).resolve().parents[1] / 'static'
        errors, submissions, cancellations, pending = [], [], [], []
        scenario = {'status': 'processing', 'phase': 'manual_verification',
                    'message': '闲鱼要求手动完成滑块验证。', 'remaining_seconds': 178}
        mode = 'normal'

        def route(r):
            req = r.request
            u = urlsplit(req.url)
            p = u.path
            if u.netloc != 'demo.test':
                return r.abort()
            if p == '/admin':
                html = inject_admin_asset_versions((static / 'index.html').read_text(encoding='utf8'), static)
                return r.fulfill(content_type='text/html', body=html)
            if p == '/password-login':
                submissions.append(req.method)
                if mode == 'expired':
                    return r.fulfill(status=401, json={'detail': 'expired'})
                if mode == 'slow':
                    return pending.append(r)
                return r.fulfill(json=dict(success=True, session_id='demo-run'))
            if p == '/password-login/check/demo-run':
                if mode == 'lost':
                    return r.abort()
                if mode == 'delayed':
                    return pending.append(r)
                if mode == 'forbidden':
                    return r.fulfill(status=403, json={})
                return r.fulfill(json=scenario)
            if p == '/password-login/cancel/demo-run':
                cancellations.append(req.method)
                if mode == 'cancel_error':
                    return r.abort()
                return r.fulfill(json=dict(success=True, status='cancelled'))
            if p == '/static/missing.png':
                return r.fulfill(status=404, body='missing')
            if p.startswith('/static/') or p in ('/verify', '/registration-status', '/api/login-captcha-enabled'):
                response = self.client.get(p, headers=self.headers)
                return r.fulfill(status=response.status_code, body=response.content,
                                 content_type=response.headers.get('content-type', 'text/plain'))
            if p.startswith(('/cookies', '/accounts')):
                return r.fulfill(json=[])
            return r.fulfill(json={'success': True, 'data': []})

        with sync_playwright() as pw:
            if not Path(pw.chromium.executable_path).is_file():
                self.skipTest('Chromium not installed')
            browser = pw.chromium.launch(headless=True, args=['--no-sandbox'])
            page = browser.new_page(viewport={'width': 1360, 'height': 900})
            page.set_default_timeout(5000)
            page.route('**/*', route)
            page.on('dialog', lambda d: d.accept())
            page.on('pageerror', lambda e: errors.append(str(e)[:90]))
            page.add_init_script("localStorage.setItem('auth_token','demo')")
            page.goto('http://demo.test/admin', wait_until='domcontentloaded')
            page.wait_for_function('() => Boolean(window.handlePasswordLogin && window.showSection)')
            page.evaluate("showSection('accounts')")
            page.locator('#accountAddMethods .password-login-btn').click()
            submit = page.locator('#passwordLoginFormElement [type=submit]')
            cancel = page.locator('#passwordLoginCancel')
            message = page.locator('#passwordLoginMessage')
            password = page.locator('#passwordLoginPassword')
            page.locator('#passwordLoginAccountId').fill('sample')
            page.locator('#passwordLoginAccount').fill('shop@example.invalid')

            def start():
                password.fill('synthetic')
                submit.click()

            def poll():
                page.evaluate('checkPasswordLoginStatus(passwordLoginPollingState)')

            start()
            expect(message).to_contain_text('178 秒')
            expect(submit).to_be_disabled()
            expect(password).to_be_disabled()
            page.evaluate("document.querySelector('#passwordLoginFormElement').requestSubmit()")
            self.assertEqual(len(submissions), 1)
            cancel.click()
            expect(message).to_contain_text('已取消')
            self.assertEqual(cancellations, ['POST'])
            expect(submit).to_be_enabled()
            expect(password).to_have_value('')
            page.set_viewport_size({'width': 375, 'height': 812})
            mode = 'expired'
            start()
            expect(message).to_contain_text('后台登录已过期')
            expect(page.locator('#passwordLoginReauth')).to_be_visible()
            self.assertTrue(message.evaluate('el => el.getBoundingClientRect().right <= innerWidth'))
            mode = 'forbidden'
            start()
            expect(message).to_contain_text('无权')
            expect(page.locator('#passwordLoginReauth')).to_be_hidden()
            mode = 'slow'
            with page.expect_request('**/password-login'):
                start()
            cancel.click()
            expect(message).to_contain_text('正在取消')
            pending.pop().fulfill(json={'success': True, 'session_id': 'demo-run'})
            expect(message).to_contain_text('已取消')
            self.assertEqual(len(cancellations), 2)

            mode = 'delayed'
            with page.expect_request('**/password-login/check/*'):
                start()
            cancel.click()
            expect(message).to_contain_text('已取消')
            mode = 'normal'
            start()
            expect(message).to_contain_text('178 秒')
            pending.pop().fulfill(json={'status': 'failed', 'message': 'stale failure'})
            page.evaluate('cancelPasswordLogin(true)')
            expect(message).to_contain_text('等待登录超时')
            mode = 'lost'
            start()
            expect(message).to_contain_text('正在重新查询')
            poll()
            poll()
            expect(message).to_contain_text('连续查询失败')
            expect(submit).to_be_enabled()

            mode = 'normal'
            scenario = dict(status='verification_required', screenshot_path='/static/missing.png')
            start()
            modal = page.locator('#passwordLoginQRModal')
            expect(modal).to_be_visible()
            expect(page.locator('#passwordLoginQRStatusText')).to_contain_text('图片加载失败')
            modal.locator('.btn-close').click()
            expect(message).to_contain_text('已取消')
            self.assertEqual(len(cancellations), 5)
            scenario = dict(status='processing', phase='manual_verification', message='滑块验证')
            page.evaluate("() => { window.showQRCodeLogin = () => { window.scanOpened = true; }; }")
            mode = 'cancel_error'
            start()
            switch = page.locator('#passwordLoginSwitch')
            switch.click()
            expect(message).to_contain_text('未能确认取消')
            self.assertFalse(page.evaluate("Boolean(window.scanOpened)"))
            mode = 'normal'
            start()
            switch.click()
            page.wait_for_function('() => window.scanOpened')
            expect(submit).to_be_hidden()
            page.locator('#accountAddMethods .password-login-btn').click()
            page.locator('#passwordLoginAccountId').fill('sample')
            page.locator('#passwordLoginAccount').fill('shop@example.invalid')
            scenario = dict(status='failed', message='验证已失效 <b>demo</b>')
            start()
            expect(message).to_contain_text('<b>demo</b>')
            self.assertEqual(message.locator('b').count(), 0)
            scenario = dict(status='not_found')
            start()
            expect(message).to_contain_text('服务已重启')
            scenario = dict(status='success')
            start()
            expect(message).to_contain_text('登录成功')
            expect(password).to_have_value('')
            expect(page.locator('#passwordLoginAccount')).to_have_value('')
            expect(submit).to_be_enabled()
            self.assertEqual(errors, [])
            browser.close()
