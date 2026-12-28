"""Synthetic orders only. The seller page, platform action, provider and transport are all mocked."""
import asyncio
import unittest
from unittest.mock import AsyncMock, Mock

import test_sku_delivery as fixture
from support import IsolatedDatabaseMixin
from utils import receipt_delivery as receipt, sku_delivery as sku


class ReceiptDeliveryTests(IsolatedDatabaseMixin, unittest.TestCase):
    def setUp(self):
        fixture.SkuDeliveryTests.setUp(self)
        self.live.ws = object()
        self.live.auto_confirm = AsyncMock(return_value={'success': True})
        self.live._send_delivery_steps = AsyncMock()
        self.live.send_delivery_steps_once = AsyncMock()
        self.live._check_buyer_blacklist_for_action = Mock(return_value=None)
        self.live.fetch_order_detail_info = AsyncMock(side_effect=self.detail)
        self.oid = '900000000000008001'
        self.platform = 'pending_ship'
        self.extra = {}
        self.rule = self.db.create_delivery_rule('',self.cards[0],user_id=self.owner,item_id='A',
                                                  trigger_mode='after_receipt')
        self.assertTrue(self.rule)
        self.order()

    def order(self, **fields):
        row = dict(item_id='A',buyer_id='buyer',cookie_id='shop',order_status='pending_ship',quantity='1',
                   sid='dialog@goofish')
        row.update(fields)
        self.assertTrue(self.db.insert_or_update_order(self.oid,**row))

    def detail(self, oid, *args, **kwargs):
        row = dict(self.db.get_order_by_id(oid))
        row.update(order_status=self.platform,order_status_source='structured_response')
        row.update(self.extra)
        return row

    def prepare(self, trigger='auto'):
        return self.live._auto_delivery('A','同名商品',self.oid,'buyer','dialog',include_meta=True,
                                        delivery_trigger=trigger)

    def pay(self):
        return asyncio.run(self.prepare())

    def job(self):
        return receipt.get(self.db,self.oid)

    def poll(self, force=True):
        if force:
            with self.db.conn:
                self.db.conn.execute('UPDATE receipt_deliveries SET next_check=0')
        asyncio.run(receipt.poll(self.db,self.live))

    def complete(self):
        self.platform = 'completed'
        self.db.insert_or_update_order(self.oid,order_status='completed',cookie_id='shop')

    def test_payment_only_marks_shipping_then_send_once(self):
        result = self.pay()
        self.assertEqual(result['outcome'],'pending',result)
        self.assertIsNone(result['content'])
        self.live.auto_confirm.assert_awaited_once_with(self.oid,'A')
        self.assertEqual(self.db.get_order_by_id(self.oid)['order_status'],'shipped')
        self.assertEqual(self.job()['state'],'waiting')
        manual=self.client.post(f'/api/orders/{self.oid}/deliver').json()
        self.assertTrue(manual['blocked'])
        self.assertFalse(manual['delivered'])
        self.assertEqual(self.db.get_delivery_rule_by_id(self.rule)['delivery_times'],0)
        self.assertFalse(self.db.get_delivery_finalization_states(self.oid))
        self.assertEqual(self.db.conn.execute('SELECT COUNT(*) FROM data_card_reservations').fetchone()[0],0)
        self.assertNotIn('synthetic-',str(self.job()))
        for trigger in ['auto','manual','external']:
            self.assertFalse(self.pay_or_trigger(trigger)['success'])
        self.platform = 'shipped'
        self.poll()
        self.live._send_delivery_steps.assert_not_awaited()
        self.live.send_msg.assert_not_awaited()
        self.complete()
        self.poll(force=False)
        self.assertEqual(self.job()['state'],'done',self.job())
        self.poll()
        self.live.auto_confirm.assert_awaited_once()
        self.live._send_delivery_steps.assert_awaited_once()
        self.assertIn('synthetic-0',str(self.live._send_delivery_steps.await_args))
        self.assertEqual(self.db.get_delivery_rule_by_id(self.rule)['delivery_times'],1)
        self.assertEqual(self.db.get_order_by_id(self.oid)['order_status'],'completed')
        self.assertEqual(self.db.get_delivery_finalization_state(self.oid,1)['status'],'finalized')
        self.assertNotIn('synthetic-',str(self.db.get_delivery_finalization_state(self.oid,1)))
        orders=self.client.get('/api/orders').json()['data']
        self.assertIn('已发券',orders[0]['receipt_delivery'])
        self.assertEqual(receipt.statuses(self.db,self.other,'shop'),{})

    def pay_or_trigger(self,trigger):
        return asyncio.run(self.prepare(trigger))

    def test_mismatched_or_stale_evidence_never_authorizes(self):
        for fields in [dict(order_id='other'),dict(order_status_source='body'),dict(from_cache=True),
                       dict(buyer_id='other'),dict(item_id='other'),dict(order_status='completed')]:
            self.extra=fields
            self.assertFalse(self.pay()['success'])
            self.assertIsNone(self.job())
        self.live.auto_confirm.assert_not_called()
        self.extra={}
        self.pay()
        self.complete()
        for fields in [dict(order_id='other'),dict(order_status_source='body'),dict(from_cache=True),
                       dict(buyer_id='other'),dict(item_id='other'),dict(order_status='shipped')]:
            self.extra=fields
            self.poll()
            self.assertEqual(self.job()['state'],'waiting')
        self.live._send_delivery_steps.assert_not_called()

    def test_deactivated_rule_and_manual_or_external_cannot_bypass_wait(self):
        for trigger in ('manual','external'):
            self.assertEqual(self.pay_or_trigger(trigger)['outcome'],'blocked_trigger')
        self.live.auto_confirm.assert_not_called()
        self.pay()
        self.db.update_delivery_rule(self.rule,trigger_mode='auto',user_id=self.owner)
        self.complete()
        self.poll()
        self.assertEqual(self.job()['state'],'blocked')
        for trigger in ('manual','auto','external'):
            self.assertFalse(self.pay_or_trigger(trigger)['success'])
        self.live._send_delivery_steps.assert_not_called()
        self.db.update_delivery_rule(self.rule,trigger_mode='after_receipt',user_id=self.owner)
        self.poll()
        self.live._send_delivery_steps.assert_awaited_once()

    def test_refund_wait_close_and_account_isolation(self):
        self.pay()
        self.platform='completed'
        self.db.insert_or_update_order(self.oid,order_status='refunding')
        self.poll()
        self.assertIn('退款中',receipt.statuses(self.db,self.owner,'shop')[self.oid])
        self.db.insert_or_update_order(self.oid,order_status='cancelled')
        self.poll()
        self.assertEqual(self.job()['state'],'cancelled')
        self.complete()
        self.poll()
        self.live._send_delivery_steps.assert_not_awaited()
        with self.db.conn:
            self.db.conn.execute("UPDATE cookies SET user_id=? WHERE id='shop'",(self.other,))
        self.assertIsNone(self.job())

    def test_ambiguous_confirmation_reconciles_and_rechecks_after_restart(self):
        self.live.auto_confirm.return_value={'success':False}
        self.pay()
        self.assertEqual(self.job()['state'],'confirming')
        self.assertEqual(self.db.get_order_by_id(self.oid)['order_status'],'pending_ship')
        self.platform='shipped'
        self.poll()
        self.live.auto_confirm.assert_awaited_once()
        self.assertEqual(self.job()['state'],'waiting')
        other=self.database_type(self.db.db_path)
        try:
            self.assertEqual(receipt.get(other,self.oid)['state'],'waiting')
        finally:
            other.close()
        self.platform='completed'
        self.poll()
        self.live._send_delivery_steps.assert_awaited_once()

    def test_simultaneous_polls_no_replay_on_unclear_send(self):
        self.pay()
        self.live._send_delivery_steps.side_effect=TimeoutError()
        self.complete()
        async def run():
            await asyncio.gather(*(receipt.poll(self.db,self.live) for _ in range(3)))
        asyncio.run(run())
        self.assertEqual(self.job()['state'],'review')
        self.poll()
        self.live._send_delivery_steps.assert_awaited_once()
        with self.db.conn:
            self.db.conn.execute("UPDATE data_card_reservations SET created_at=datetime('now','-3 hours')")
        self.assertEqual(self.db.recover_stale_batch_data_reservations(),0)

    def test_stock_count_and_multi_quantity(self):
        self.order(quantity='2')
        self.db.update_item_multi_quantity_delivery_status('shop','A',True)
        self.pay()
        self.assertEqual(self.job()['units'],2)
        self.assertIsNone(self.db.reserve_batch_data(self.cards[0],'other'))
        self.complete()
        self.poll()
        self.assertEqual(self.job()['sent'],2)
        self.live.auto_confirm.assert_awaited_once()
        self.assertEqual(self.live._send_delivery_steps.await_count,2)
        self.assertIn('reserve-0',str(self.live._send_delivery_steps.await_args))
        self.assertEqual(self.db.get_delivery_rule_by_id(self.rule)['delivery_times'],2)

    def test_log_for_item_rule_without_keyword_respects_owner(self):
        for uid in (self.owner, self.other):
            self.db.create_delivery_log(user_id=uid, rule_id=self.rule, item_id='A')
        row = self.db.get_recent_delivery_logs(self.owner)[0]
        self.assertEqual(row['rule_item_id'], 'A')
        self.assertEqual(row['card_name'], '月卡库存')
        other = self.db.get_recent_delivery_logs(self.other)[0]
        for field in ('rule_description', 'card_name', 'rule_item_id'):
            self.assertIsNone(other[field])

    def test_recheck_ordinary_sku_binding_before_release(self):
        self.db.update_item_multi_spec_status('shop', 'A', True)
        self.order(spec_name='套餐类型', spec_value='月卡')
        monthly = dict(item_id='A', spec_name='套餐类型', spec_value='月卡')
        yearly = dict(monthly, spec_value='年卡')
        def change(*entries):
            self.assertTrue(self.db.update_delivery_rule(
                self.rule, user_id=self.owner, spec_rules=list(entries)))
        change(yearly, monthly)
        self.assertEqual(self.pay()['outcome'], 'pending')
        self.live.auto_confirm.assert_awaited_once()
        self.live._send_delivery_steps.assert_not_awaited()
        self.complete()
        change(yearly, dict(monthly, item_id='B'))
        self.poll()
        self.assertEqual(self.job()['state'], 'blocked')
        self.live._send_delivery_steps.assert_not_awaited()
        change(monthly)
        self.poll()
        self.assertEqual(self.job()['state'], 'done')
        self.live._send_delivery_steps.assert_awaited_once()
        self.assertIn('synthetic-0', str(self.live._send_delivery_steps.await_args))

    def test_sku_specific_delay_and_revoke(self):
        self.cfg.rows[1].trigger='after_receipt'
        sku.save(self.db,self.scope,self.cfg)
        self.order(spec_name='套餐类型',spec_value='年卡')
        with self.db.conn:
            self.db.conn.execute('UPDATE cards SET delay_seconds=120 WHERE id=?',(self.cards[1],))
        self.pay()
        self.assertEqual(self.job()['card_id'],self.cards[1])
        self.complete()
        self.poll()
        self.assertEqual(self.job()['state'],'delay')
        self.poll(force=False)
        self.live._send_delivery_steps.assert_not_called()
        self.db.update_auto_confirm('shop',False)
        self.poll()
        self.live._send_delivery_steps.assert_not_called()
        self.db.update_auto_confirm('shop',True)
        self.poll()
        self.assertIn('synthetic-1',str(self.live._send_delivery_steps.await_args))
        self.assertEqual(self.job()['state'],'done')

    def test_existing_rule_still_immediate_and_completed_history_never_queued(self):
        self.complete()
        self.pay()
        self.assertIsNone(self.job())
        self.live.auto_confirm.assert_not_called()
        self.db.update_delivery_rule(self.rule,trigger_mode='auto',user_id=self.owner)
        self.platform='pending_ship'
        self.order()
        self.assertTrue(self.pay()['success'])

    def test_configuration_crud_and_no_sid(self):
        resp = self.client.get('/delivery-rules/'+str(self.rule))
        self.assertEqual(resp.json()['trigger_mode'],'after_receipt')
        with self.db.conn:
            self.db.conn.execute('UPDATE orders SET sid=NULL')
        self.pay()
        self.complete()
        self.poll()
        self.live.send_delivery_steps_once.assert_awaited_once()
        self.live._send_delivery_steps.assert_not_awaited()

    def test_real_detail_parser_and_fresh_read_only(self):
        from collections import defaultdict
        from types import SimpleNamespace
        from unittest import mock
        from utils.order_detail_fetcher import OrderDetailFetcher
        import test_order_shipping as sample
        import XianyuAutoAsync as x
        live = self.live
        live.cookies_str = 'synthetic'
        live._order_detail_locks = defaultdict(asyncio.Lock)
        live._order_detail_lock_times = {}
        fetcher = OrderDetailFetcher(cookie_string='fake')
        fetcher._reset_amount_capture(sample.OID)
        for title,expected in [
            ('待发货','pending_ship'), ('买家已付款，请尽快发货','pending_ship'),
            ('等待买家确认收货','shipped'), ('已发货，等待买家确认收货','shipped'),
            ('买家确认收货，交易成功','completed'), ('交易成功','completed'),
            ('交易完成','completed'), ('退款中','refunding'), ('售后处理中','refunding'),
            ('交易关闭','cancelled'), ('提醒买家确认收货','unknown'),
            ('卡券名称 交易成功','unknown'), ('等待买家确认收货后交易成功','unknown')]:
            self.assertEqual(fetcher._receipt_title_status(title),expected,title)
        self.assertNotEqual(fetcher._extract_status_from_text('等待买家确认收货',source='selector'),'completed')
        fetcher.page = mock.MagicMock(url=sample.PAGE)
        fetcher.page.title = AsyncMock(return_value='详情')
        fetcher.page.wait_for_load_state = AsyncMock()
        fetcher.page.inner_text = AsyncMock(return_value='交易成功')
        fetcher._ensure_browser_ready = AsyncMock(return_value=True)
        fetcher._get_sku_content = AsyncMock(return_value={'amount':'22','quantity':'1'})
        fetcher._get_order_status = AsyncMock(return_value='completed')
        fetcher._get_order_time_fields = AsyncMock(return_value={})

        async def open_page(*args, **kwargs):
            await fetcher._process_order_detail_response(sample.response(data),sample.OID)
            return SimpleNamespace(status=200)

        fetcher.page.goto = open_page
        def component(title):
            return dict(render='orderStatusVO',data={'orderStatusInfo':{'title':title}})

        with mock.patch('utils.order_detail_fetcher.asyncio.sleep',new=AsyncMock()), \
                mock.patch('utils.order_detail_fetcher.fetch_order_detail_simple',new=AsyncMock()) as fetch:
            for data,expected in [
                (sample.payload(component('买家已付款，请尽快发货')),'pending_ship'),
                (sample.payload(component('交易完成')),'completed'),
                (sample.payload(component('已发货，等待买家确认收货')),'shipped'),
                (sample.payload(component('退款中')),'refunding'),
                (sample.payload(component('交易完成'),component('退款中')),None),
                (sample.payload(dict(component('交易成功'),render='messageVO')),None),
                (dict(sample.payload(component('交易完成')),bizOrderId='other'),None),
                (dict(sample.payload(component('交易完成')),ret=['FAIL']),None),
                (sample.payload(component('去确认收货')),None)]:
                raw = asyncio.run(fetcher.fetch_order_detail(sample.OID,force_refresh=True))
                self.assertIsNotNone(raw)
                fetch.return_value = raw
                result = asyncio.run(x.XianyuLive.fetch_order_detail_info(
                    live,sample.OID,force_refresh=True,receipt_only=True))
                self.assertEqual(result and result['order_status'],expected,data)
                self.assertTrue(fetch.await_args.kwargs['force_refresh'])
            for raw in [dict(order_id=sample.OID,from_cache=True),dict(order_id='other')]:
                fetch.return_value = dict(raw,_receipt_status='completed')
                self.assertIsNone(asyncio.run(x.XianyuLive.fetch_order_detail_info(
                    live,sample.OID,force_refresh=True,receipt_only=True)))
        self.assertIsNone(self.db.get_order_by_id(sample.OID))

    def test_missing_status_then_reconciliation_no_backfill(self):
        self.live.fetch_order_detail_info = AsyncMock(return_value=None)
        self.pay()
        self.assertEqual(self.job()['state'],'checking')
        self.live.auto_confirm.assert_not_called()
        self.live.fetch_order_detail_info = AsyncMock(side_effect=self.detail)
        self.poll()
        self.live.auto_confirm.assert_awaited_once()
        self.assertEqual(self.job()['state'],'waiting')
        self.live._send_delivery_steps.assert_not_called()

    def test_missing_status_then_already_shipped_no_backfill(self):
        self.live.fetch_order_detail_info = AsyncMock(return_value=None)
        self.pay()
        self.live.fetch_order_detail_info = AsyncMock(side_effect=self.detail)
        self.complete()
        self.poll()
        self.assertEqual(self.job()['state'],'review')
        self.live.auto_confirm.assert_not_called()
        self.live._send_delivery_steps.assert_not_called()

    def test_interrupted_send_and_reserved_sku_stock(self):
        self.cfg.rows[1].trigger='after_receipt'
        sku.save(self.db,self.scope,self.cfg)
        self.order(spec_name='套餐类型',spec_value='年卡',quantity='2')
        self.db.update_item_multi_quantity_delivery_status('shop','A',True)
        self.pay()
        self.assertEqual(sku.card_list(self.db,self.owner)[self.cards[1]]['stock'],0)
        self.complete()
        self.assertTrue(receipt.move(self.db,self.job(),'sending'))
        self.poll()
        self.assertEqual(self.job()['state'],'review')
        self.live._send_delivery_steps.assert_not_called()

    def test_message_status_does_not_confuse_waiting_with_completed(self):
        from order_status_handler import OrderStatusHandler
        match = OrderStatusHandler()._match_system_status_from_text
        for title in ('已发货，等待买家确认收货','提醒买家确认收货','等待买家确认收货'):
            self.assertEqual(match(title),'shipped')
        self.assertEqual(match('[买家确认收货，交易成功]'),'completed')

    def test_normal_payment_handler_two_units_and_repeated_notification(self):
        live = self.live
        live.last_delivery_time,live.delivery_cooldown = {},60
        live.delivery_sent_orders = set()
        live._ensure_item_owned_by_current_account = AsyncMock(return_value=True)
        live.send_delivery_failure_notification = AsyncMock()
        live._extract_order_id = Mock(return_value=self.oid)
        live.is_lock_held = Mock(return_value=False)
        live._is_trustworthy_buyer_id = Mock(return_value=True)
        self.db.update_item_multi_quantity_delivery_status('shop','A',True)
        self.order(quantity='2',order_status='processing')
        for _ in range(2):
            asyncio.run(live._handle_auto_delivery(live.ws,{},'sample','buyer','A','dialog','now'))
            self.assertEqual(self.db.get_order_by_id(self.oid)['order_status'],'shipped')
        self.assertEqual(self.job()['units'],2)
        live.auto_confirm.assert_awaited_once()
        live._send_delivery_steps.assert_not_called()
        live.send_delivery_failure_notification.assert_not_called()
        self.complete()
        self.poll(force=False)
        self.assertEqual(live._send_delivery_steps.await_count,2)

    def test_simple_payment_and_recovery_only_mark_once(self):
        live=self.live
        live.can_auto_delivery=Mock(return_value=True)
        live.is_lock_held=Mock(return_value=False)
        live._ensure_item_owned_by_current_account=AsyncMock(return_value=True)
        live.send_delivery_failure_notification=AsyncMock()
        asyncio.run(live._handle_simple_message_auto_delivery(
            live.ws,self.oid,'A','buyer','dialog','now','synthetic'))
        live.auto_confirm.assert_awaited_once()
        self.assertEqual(self.job()['state'],'waiting')
        asyncio.run(live._send_recovered_delivery_without_sid(
            self.db.get_order_by_id(self.oid),order_id=self.oid,item_id='A',buyer_id='buyer',source='synthetic'))
        live._send_delivery_steps.assert_not_called()
        live.send_delivery_steps_once.assert_not_called()
        live.auto_confirm.assert_awaited_once()
        live.send_delivery_failure_notification.assert_not_called()

    def test_api_invoked_only_on_verified_completion_and_refund_pause(self):
        api = self.db.create_card(name='模拟接口',card_type='api',user_id=self.owner,
                                  api_config={'url':'https://provider.invalid/test'})
        self.db.update_delivery_rule(self.rule,card_id=api,user_id=self.owner)
        self.live._fetch_api_card_result.return_value = {'outcome':'ok','content':'demo-code'}
        self.assertEqual(self.pay()['outcome'],'pending')
        self.platform='refunding'
        self.poll()
        self.assertEqual(self.job()['state'],'refunding')
        self.live._fetch_api_card_result.assert_not_called()
        self.complete()
        self.poll(force=False)
        self.poll()
        self.live._fetch_api_card_result.assert_awaited_once()
        self.live._send_delivery_steps.assert_awaited_once()
        self.assertEqual(self.job()['state'],'done')

    def test_insufficient_stock_and_changed_quantity_do_not_mark(self):
        self.db.update_item_multi_quantity_delivery_status('shop','A',True)
        self.order(quantity='3')
        self.assertEqual(self.pay()['outcome'],'failed')
        self.assertIsNone(self.job())
        self.order(quantity='1')
        self.extra={'quantity':'2'}
        self.pay()
        self.assertIsNone(self.job())
        self.live.auto_confirm.assert_not_called()

    def test_ambiguous_prior_reservation_blocks_new_flow(self):
        self.assertTrue(self.db.reserve_batch_data(self.cards[0],self.oid,cookie_id='shop',buyer_id='buyer'))
        self.assertEqual(self.pay()['outcome'],'failed')
        self.assertIsNone(self.job())
        self.live.auto_confirm.assert_not_called()

    def test_refund_final_closure_releases_stock_even_without_notification(self):
        self.pay()
        self.db.insert_or_update_order(self.oid,order_status='refunding')
        self.platform='cancelled'
        self.poll()
        self.assertEqual(self.job()['state'],'cancelled')
        self.assertEqual(receipt.held_units(self.db,self.cards[0]),0)
        self.assertIn('交易关闭',receipt.statuses(self.db,self.owner,'shop')[self.oid])
        self.live._send_delivery_steps.assert_not_called()
