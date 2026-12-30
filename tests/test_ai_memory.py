"""Exercise the actual model input and asynchronous delivery pipeline with synthetic chats."""
import asyncio
import unittest
from unittest.mock import AsyncMock, Mock, patch

from support import IsolatedDatabaseMixin
from utils import ai_memory as memory, ai_product as product


class ChatContextTests(IsolatedDatabaseMixin, unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        import ai_reply_engine
        import XianyuAutoAsync as x

        for name in ('db_manager.db_manager', 'ai_reply_engine.db_manager', 'XianyuAutoAsync.db_manager'):
            self.enterContext(patch(name, self.db))
        self.enterContext(patch('chat_event_hub.publish_chat_message'))
        self.enterContext(patch.object(x, 'AUTO_REPLY', {'enabled': True}))
        self.enterContext(patch.object(x.pause_manager, 'is_chat_paused', return_value=False))
        self.engine = ai_reply_engine.AIReplyEngine()
        self.enterContext(patch.object(ai_reply_engine, 'ai_reply_engine', self.engine))
        self.model = self.enterContext(patch.object(self.engine, '_dispatch_api_call', return_value='模拟回复'))
        with self.db.conn:
            for table in ['sku_catalog','item_info','ai_product_reviewed','ai_product_knowledge','chat_messages','ai_conversations','ai_memory_reset','ai_reply_pauses']:
                self.db.conn.execute('DELETE FROM '+table)
        if hasattr(self.db,'_ai_previews'):
            self.db._ai_previews.clear()
        self.db.save_cookie('acc','synthetic',1)
        self.db.save_cookie('other','synthetic',1)
        self.configure()
        live = self.live = x.XianyuLive.__new__(x.XianyuLive)
        live.cookie_id, live.myid = 'acc','seller'
        live._feature_enabled = Mock(return_value=True)
        live._check_buyer_blacklist_for_action = Mock(return_value=False)
        live._apply_message_filters = AsyncMock(return_value={})
        live.get_item_specific_reply = AsyncMock(return_value=None)
        live.get_item_info = AsyncMock(return_value={})
        live.get_keyword_reply = AsyncMock(return_value=None)
        live.get_default_reply = AsyncMock(return_value=None)
        live.list_conversation_messages_page = AsyncMock()
        live.send_msg = AsyncMock()
        live.background_tasks = set()
        live.message_debounce_tasks = {}
        live._message_debounce_delay = .04
        live.message_debounce_lock = asyncio.Lock()
        live.processed_message_ids = {}
        live.pending_message_ids = {}
        live.processed_message_ids_lock = asyncio.Lock()
        live.processed_message_ids_max_size = 10000
        live.message_expire_time = 3600
        live.pending_message_expire_time = 300

    def configure(self, **opts):
        self.assertTrue(self.db.save_ai_reply_settings('acc', {'ai_enabled':True,'memory':opts}))

    def add(self, text, source=None, item='i', buyer='buyer', account='acc', chat='c', visible=True):
        n = self.db.save_chat_message(account,chat,'seller' if source else buyer,'模拟',text,
                                      item_id=item,direction=1 if source else 2,
                                      reply_source=source,ai_visible=visible)
        self.assertTrue(n)
        return n

    async def process(self, text):
        row = self.add(text)
        await self.live._process_chat_message_reply({},'ws','模拟','buyer',text,'i','c','time',ai_batch=[(row,text)])

    def prompt(self):
        return self.model.call_args.args[1][-1]['content']

    def test_bargain_memory_and_protected_api_key_coexist(self):
        data = dict(api_key='test-key', bargain_config='{"mode":"disabled"}',
                    use_auto_reply_as_prompt=True, use_item_chat_history_as_prompt=True)
        self.configure(limit=29)
        self.assertTrue(self.db.save_ai_reply_settings('acc', data))
        for saved in (self.db.get_ai_reply_settings('acc'), self.db.get_all_ai_reply_settings()['acc']):
            self.assertEqual(saved['memory']['limit'], 29)
            self.assertEqual({key:saved[key] for key in data}, data)
        stored, = self.db.conn.execute("SELECT api_key FROM ai_reply_settings WHERE cookie_id='acc'").fetchone()
        self.assertNotEqual(stored, data['api_key'])

    def test_item_reference_respects_visibility_reset_transfer_and_sources(self):
        reference = lambda: self.db.get_item_chat_history_context('acc', 'i', exclude_chat_id='c')
        self.add('支持安卓系统吗', chat='p@goofish')
        self.add('支持安卓和苹果', '手动', chat='p@goofish')
        self.add('仅供内部使用', '手动', chat='p@goofish', visible=False)
        self.add('支持联机吗', chat='c@goofish')
        self.add('可以联机', '手动', chat='c@goofish')
        self.assertIn('支持安卓和苹果', reference())
        self.assertNotIn('仅供内部', reference())
        self.assertNotIn('可以联机', reference())
        self.configure(manual=False)
        self.assertFalse(reference())
        self.configure()
        memory.reset(self.db, 'acc', 'p')
        self.assertFalse(reference())
        self.assertEqual(self.db.get_item_chat_counts_by_cookie('acc'), {'i': 2})
        self.add('支持多人模式吗', chat='p')
        self.add('支持四人模式', '手动', chat='p')
        self.assertIn('四人模式', reference())
        with self.db.conn:
            self.db.conn.execute("UPDATE cookies SET user_id=user_id+1 WHERE id='acc'")
            self.db.conn.execute("UPDATE cookies SET user_id=user_id-1 WHERE id='acc'")
        self.assertFalse(reference())
        self.assertEqual(self.db.get_item_chat_counts_by_cookie('acc'), {})

    async def test_debounce_keeps_order_sends_only_once(self):
        for message in ('要深蓝色','大号','还有货吗'):
            row = self.add(message,visible=False)
            await self.live._schedule_debounced_reply('c',{},'ws','模拟','buyer',message,'i','time',
                                                       dedupe_message_id=str(row),chat_row_id=row)
            await asyncio.sleep(0)
        await asyncio.gather(*list(self.live.background_tasks))
        self.live.send_msg.assert_awaited_once()
        self.model.assert_called_once()
        prompt = self.prompt()
        self.assertIn('要深蓝色\n大号\n还有货吗',prompt)
        self.assertEqual(prompt.count('还有货吗'),1)
        self.assertIn('第1轮',prompt)
        self.live.list_conversation_messages_page.assert_not_called()
        await self.process('能便宜吗')
        self.assertEqual(self.prompt().count('模拟回复'),1)
        self.assertIn('深蓝色',self.prompt())

    async def test_slow_first_filter_and_replayed_platform_message(self):
        first = self.add('大号蓝色',visible=False)
        last = self.add('能发货吗',visible=False)

        async def schedule(row, text, uid):
            await self.live._schedule_debounced_reply(
                'c',{},'ws','模拟','buyer',text,'i','time',dedupe_message_id=uid,chat_row_id=row)

        await schedule(last, '能发货吗', 'second')
        await schedule(first, '大号蓝色', 'first')
        await asyncio.gather(*list(self.live.background_tasks))
        self.assertIn('大号蓝色\n能发货吗', self.prompt())
        self.assertFalse(self.live.pending_message_ids)
        self.live.processed_message_ids.clear()
        replay = self.add('大号蓝色',visible=False)
        await schedule(replay, '大号蓝色', 'first')
        await asyncio.gather(*list(self.live.background_tasks))
        self.model.assert_called_once()
        self.live.send_msg.assert_awaited_once()
        await self.process('还有吗')
        self.assertEqual(self.prompt().count('大号蓝色'), 1)

    async def test_auto_echo_is_separate_from_manual_and_unmarked_on_failure(self):
        from chat_event_hub import SelfSendDedup, self_send_dedup
        key = ('acc','c','seller','模拟回复')
        auto = SelfSendDedup()
        with patch('chat_event_hub.auto_send_dedup', auto):
            await self.process('第一次')
            self.assertFalse(self_send_dedup.consume(*key))
            self.assertFalse(auto.consume('acc','other','seller',key[-1]))
            self.assertTrue(auto.consume(*key))
            self.assertFalse(auto.consume(*key))
            self.live.send_msg.return_value = False
            await self.process('失败')
            self.assertFalse(auto.consume(*key))
            self.live.send_msg.side_effect = OSError('synthetic')
            await self.process('异常')
            self.assertFalse(auto.consume(*key))

    async def test_transfer_invalidates_preview_in_the_same_second(self):
        import time
        self.add('归属变更之前')
        with patch('utils.ai_memory.time.time', return_value=int(time.time())+0.95):
            memory.preview(self.db, 'acc', 'c', {'current':'转移前'})
            with self.db.conn:
                self.db.conn.execute("UPDATE cookies SET user_id=user_id+1 WHERE id='acc'")
            self.assertIsNone(memory.preview(self.db, 'acc','c'))
            self.assertGreater(memory.boundary(self.db, 'acc','c')[0], 0)

    async def test_transcript_scope_source_order_and_redaction(self):
        self.add('苹果手机')
        self.add('85元包邮','手动',None)
        self.add('预售七天','关键词')
        self.add('周日休息','默认')
        self.add('人工确认','指定商品')
        self.add('电话13812345678，验证码 1234')
        self.add('被过滤的内容',visible=False)
        self.add('其他账号',account='other')
        self.add('其他买家',buyer='b')
        self.add('别人的报价','手动')
        self.add('其他会话',chat='x')
        self.add('另一件商品',item='j')
        self.add('商品乙报价','手动',None)
        await self.process('刚才说的价格呢')
        prompt = self.prompt()
        self.assertLess(prompt.index('苹果手机'),prompt.index('85元包邮'))
        for present in ('预售七天','周日休息','人工确认','已隐藏'):
            self.assertIn(present,prompt)
        for absent in ('被过滤的内容','其他账号','其他买家','别人的报价','其他会话','另一件商品','商品乙报价','13812345678','1234'):
            self.assertNotIn(absent,prompt)
        self.configure(manual=False,rules=False)
        await self.process('下一句')
        for absent in ('预售七天','85元包邮','周日休息','人工确认'):
            self.assertNotIn(absent,self.prompt())

    async def test_long_dialogue_paged_summary_controls_and_reset(self):
        self.add('我需要标准版')
        self.add('最低 85 元包邮','手动')
        for i in range(270):
            self.add(f'普通内容{i}')
        self.configure(limit=5)
        await self.process('有货吗')
        self.assertIn('最低 85 元包邮',self.prompt())
        self.assertIn('普通内容269',self.prompt())
        self.assertNotIn('普通内容100',self.prompt())
        snapshot = memory.preview(self.db,'acc','c')
        self.assertEqual(len(snapshot['history']),5)
        self.configure(summary=False,limit=5)
        await self.process('现在呢')
        self.assertNotIn('85 元',self.prompt())
        memory.reset(self.db,'acc','c@goofish')
        self.assertIsNone(memory.preview(self.db,'acc','c'))
        self.assertTrue(self.db.get_chat_messages('acc','c'))
        self.configure(remote=True)
        await self.process('清除后')
        self.assertNotIn('模拟回复',self.prompt())
        self.assertNotIn('最低',self.prompt())
        self.live.list_conversation_messages_page.assert_not_called()
        self.configure(enabled=False)
        await self.process('单轮')
        self.assertNotIn('清除后',self.prompt())

    async def test_filtered_failed_and_stale_drafts_never_become_history(self):
        self.live._apply_message_filters = AsyncMock(side_effect=[{}, {'matched':True,'skip_ai_reply':True}])
        await self.process('先问')
        self.live.send_msg.assert_not_awaited()
        self.live._apply_message_filters = AsyncMock(return_value={})
        self.live.send_msg.side_effect = OSError('synthetic failure')
        await self.process('发送失败')
        self.live.send_msg.reset_mock(side_effect=True)
        def newer(*args):
            self.add('新问题')
            return '过期回复'
        self.model.side_effect = newer
        await self.process('正在生成')
        self.live.send_msg.assert_not_awaited()
        self.model.side_effect = None
        await self.process('最后一次')
        self.assertNotIn('模拟回复',self.prompt())
        self.assertNotIn('过期回复',self.prompt())
        self.live.send_msg.assert_awaited_once()

    async def test_remote_opt_in_dedup_scope_and_fallback(self):
        import json
        def row(uid, sender, text, item='i'):
            return {'messageId':uid,'createTime':1700000000000,
                    'message':{'extension':json.dumps({'senderUserId':sender,'itemId':item,'reminderContent':text})}}
        self.configure(remote=True)
        self.live.list_conversation_messages_page.return_value = {'userMessageModels':[
            row('1','buyer','以前的问题'),row('1','buyer','以前的问题'),
            row('2','other','外人消息'),row('3','buyer','其他商品','j')]}
        await self.process('接着聊')
        self.assertEqual(self.prompt().count('以前的问题'),1)
        self.assertNotIn('外人消息',self.prompt())
        self.assertNotIn('其他商品',self.prompt())
        self.live.list_conversation_messages_page.side_effect = TimeoutError()
        await self.process('补查超时')
        self.assertIn('接着聊',self.prompt())
        self.assertIn('补查超时',self.prompt())

    async def test_settings_upgrade_and_fallback_item(self):
        self.configure(limit=23,delay=4)
        self.db.save_ai_reply_settings('acc',{'ai_enabled':True})
        self.add('第一句')
        self.add('缺商品',item='auto_buyer_123')
        self.assertEqual(memory.effective_item(self.db,'acc','c','buyer','auto_buyer_123'),'i')
        self.assertEqual(memory.effective_item(self.db,'acc','c','other','auto_buyer_456'),'auto_buyer_456')
        self.assertEqual(self.db.get_ai_reply_settings('acc')['memory']['limit'],23)
        memory.reset(self.db,'acc','c')
        self.assertIsNone(self.db.get_latest_chat_item_id('acc', 'c', 'buyer'))
        self.add('重新选择', item='j')
        self.add('没有商品', item='未知商品')
        self.assertEqual(self.db.get_latest_chat_item_id('acc', 'c', 'buyer'), 'j')
        self.assertIsNone(self.db.get_latest_chat_item_id('acc', 'c', 'another'))
        reopened = self.database_type(self.db.db_path)
        try:
            self.assertGreater(memory.boundary(reopened,'acc','c')[0],0)
            self.assertEqual(reopened.get_ai_reply_settings('acc')['memory']['delay'],4)
        finally:
            reopened.close()


    def set_product(self, **data):
        self.db.save_item_info('acc','i',{'title':'示例商品'})
        return product.save(self.db,1,'acc','i',product.Knowledge(revision=0,**data))

    async def test_approved_cross_chat_facts_and_aggregate_only(self):
        for chat in ('p','q'):
            self.add('安卓可以联机吗，隐私文本'+chat,chat=chat,buyer='b'+chat)
            self.add('专属折扣','手动',None,chat=chat)
        self.add('安卓安装方法',chat='p')
        self.add('安装咨询',chat='r',visible=False)
        self.add('安装教程',chat='s',item='j')
        self.add('安装说明',chat='t',account='other')
        self.set_product(answers=[dict(question='有几个关卡？',answer='标准版有十关')])
        await self.process('可以多人一起玩吗')
        prompt=self.prompt()
        for term in ('安卓支持','联机与多人玩法','标准版有十关'):
            self.assertIn(term,prompt)
        for term in ('专属折扣','隐私文本','安装与下载'):
            self.assertNotIn(term,prompt)
        memory.reset(self.db,'acc','p')
        await self.process('有几关')
        self.assertNotIn('联机与多人玩法',self.prompt())
        self.model.reset_mock()
        await self.process('有几个关卡!')
        self.model.assert_not_called()
        self.assertEqual(self.live.send_msg.await_args.args[-1],'标准版有十关')
        self.assertEqual(memory.preview(self.db,'acc','c')['source'],'已确认问答')

    async def test_trial_pending_then_configured_and_nudge(self):
        self.db.save_item_info('acc','i',{'title':'示例商品'})
        await self.process('可以先试玩一下吗')
        self.assertEqual(self.live.send_msg.await_args.args[-1],product.NO_LINK)
        self.assertEqual(len(product.followups(self.db,1)),1)
        self.set_product(trial_url='https://example.invalid/demo')
        self.live.send_msg.assert_awaited_once()
        await self.process('找到了吗？')
        self.assertEqual(self.live.send_msg.await_args.args[-1],'试玩链接：https://example.invalid/demo')
        self.model.assert_not_called()
        self.assertEqual(product.followups(self.db,1),[])
        await self.process('谢谢')
        self.assertNotIn('example.invalid',self.prompt())
        self.assertEqual(self.live.send_msg.await_args.args[-1],'模拟回复')

    async def test_trial_cancellation_failed_send_and_reset(self):
        self.live.send_msg.return_value=False
        await self.process('有试玩链接吗')
        self.assertFalse(product.followups(self.db,1))
        self.live.send_msg.return_value=True
        await self.process('试玩链接呢')
        await self.process('发给我')
        todo=product.followups(self.db,1)
        self.assertEqual(len(todo),1)
        self.add('不用发了',item=None)
        self.assertFalse(product.followups(self.db,1))
        self.add('有试玩版吗')
        self.add('稍等，帮你找一下','AI')
        self.assertTrue(product.followups(self.db,1))
        self.configure(enabled=False)
        self.assertFalse(product.followups(self.db,1))
        self.configure()
        memory.reset(self.db,'acc','c')
        self.assertFalse(product.followups(self.db,1))

    async def test_trial_filters_rules_and_knowledge_changes(self):
        self.set_product(trial_url='https://example.invalid/demo')
        self.live.get_keyword_reply.return_value='按关键词回复'
        await self.process('试玩链接')
        self.assertEqual(self.live.send_msg.await_args.args[-1],'按关键词回复')
        self.live.get_keyword_reply.return_value=None
        self.live.send_msg.reset_mock()
        self.live._apply_message_filters.side_effect=[{},dict(matched=True,skip_ai_reply=True)]
        await self.process('有试玩吗')
        self.live.send_msg.assert_not_awaited()
        async def change(**kwargs):
            if kwargs.get('message_source')=='ai':
                product.save(self.db,1,'acc','i',product.Knowledge(revision=1))
            return {}
        self.live._apply_message_filters.side_effect=change
        await self.process('试玩地址')
        self.live.send_msg.assert_not_awaited()
        self.model.assert_not_called()

    async def test_model_promises_fake_links_and_detail_questions(self):
        self.set_product(trial_url='https://example.invalid/demo')
        for reply in ('我去找下试玩链接','等等，这个我需要看一看','试玩地址 https://fake.invalid/'):
            self.model.return_value=reply
            await self.process('试玩版和正式版有什么区别？')
            self.assertEqual(self.live.send_msg.await_args.args[-1],product.NO_INFO)
        self.assertFalse(product.followups(self.db,1))
        self.model.return_value='可以在安卓上玩'
        await self.process('试玩版支持安卓吗')
        self.assertEqual(self.live.send_msg.await_args.args[-1],'可以在安卓上玩')

    async def test_exact_sku_quote_overrides_old_history_and_faq(self):
        self.set_product(prices=[dict(name='单机',price='129'),dict(name='单机+联机',alias='联机',price='359')],
                         answers=[dict(question='联机多少钱',answer='联机是129元')])
        self.add('联机只要129元','AI')
        for text,answer in [('联机多少钱','单机+联机 359 元。'),
                            ('129是联机价格嘛','129 元对应单机，单机+联机是 359 元。'),
                            ('你确定吗','129 元对应单机，单机+联机是 359 元。'),
                            ('那单机呢','单机 129 元。'),
                            ('单机加联机多少钱','单机+联机 359 元。'),
                            ('129能拍联机版吗','129 元对应单机，单机+联机是 359 元。')]:
            await self.process(text)
            self.assertEqual(self.live.send_msg.await_args.args[-1],answer)
            self.assertEqual(memory.preview(self.db,'acc','c')['source'],'SKU 报价')
        self.model.assert_not_called()
        self.model.return_value='联机价格为129元'
        await self.process('联机支持几个人')
        self.assertEqual(self.live.send_msg.await_args.args[-1],'单机+联机 359 元。')
        self.model.return_value='可两人一起玩'
        await self.process('联机在哪开启')
        self.assertEqual(self.live.send_msg.await_args.args[-1],'可两人一起玩')

    async def test_catalog_name_only_then_exact_cents_and_change_before_send(self):
        from utils import sku_delivery as sku
        self.db.save_item_info('acc','i',{'title':'模拟软件','price':'129'})
        groups=[[dict(name='版本',value=v)] for v in ('基础','基础+管理')]
        sku.remember(self.db,'acc','i',groups)
        await self.process('管理多少钱')
        self.assertIn('确认',self.live.send_msg.await_args.args[-1])
        self.assertNotIn('129',self.live.send_msg.await_args.args[-1])
        sku.remember(self.db,'acc','i',list(zip(groups,['129.00','359.90'])),priced=True)
        await self.process('我要带管理的')
        self.assertEqual(self.live.send_msg.await_args.args[-1],'基础+管理 359.9 元。')
        self.model.assert_not_called()
        await self.process('管理有什么功能')
        self.assertIn('基础+管理：359.9元',self.prompt())
        self.assertNotIn('商品参考价格',self.prompt())
        await self.process('多少钱')
        self.assertEqual(self.live.send_msg.await_args.args[-1],'基础+管理 359.9 元。')
        self.live.send_msg.reset_mock()
        async def change(**kwargs):
            if kwargs.get('message_source')=='ai':
                sku.remember(self.db,'acc','i',list(zip(groups,['129','399'])),priced=True)
            return {}
        self.live._apply_message_filters.side_effect=change
        await self.process('管理怎么卖')
        self.live.send_msg.assert_not_awaited()

    async def test_unknown_multi_spec_never_uses_reference_or_buyer_price(self):
        self.db.save_item_info('acc','i',{'title':'模拟软件','price':'129'})
        with self.db.conn:
            self.db.conn.execute("update item_info set is_multi_spec=1,item_price='129' where cookie_id='acc' and item_id='i'")
        await self.process('129是旗舰版吗')
        self.assertIn('确认',self.live.send_msg.await_args.args[-1])
        self.assertNotIn('129',self.live.send_msg.await_args.args[-1])
        self.model.assert_not_called()
        self.model.return_value='价格是129元'
        await self.process('介绍一下功能')
        self.assertNotIn('商品参考价格',self.prompt())
        self.assertIn('确认',self.live.send_msg.await_args.args[-1])
