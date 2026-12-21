import asyncio
import time
import types
import unittest
from unittest.mock import AsyncMock

import test_plugin
from test_plugin import Event
from scene_profiles import cached_view


class RefreshTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.p = p = test_plugin.PluginTests.make_plugin(self, dict(
            active_refresh_messages=2, cross_scene_link_enabled=True,
            history_scan_enabled=False, friend_reconcile_enabled=False, llm_max_concurrency=3))
        self.addAsyncCleanup(p.terminate)
        p.context.get_current_chat_provider_id = AsyncMock(return_value='session/model')
        p.context.llm_generate = AsyncMock(return_value=types.SimpleNamespace(completion_text='{"impression":"新印象"}'))
        await p._ensure_loaded()

    async def send(self, qq='11111', private=False, texts=('第一条','第二条')):
        for text in texts:
            await self.p.on_message(Event(dict(post_type='message', message_type='private' if private else 'group', user_id=qq), sender=qq, group='' if private else '22222', text=text, umo='private' if private else 'room'))

    async def test_session_and_retry_without_new_message(self):
        p = self.p
        await self.send()
        p.context.llm_generate.side_effect = TimeoutError()
        await p._refresh_active_users()
        self.assertTrue(p._activity_pending)
        self.assertEqual(p.context.llm_generate.await_args.kwargs['chat_provider_id'], 'session/model')
        await p._refresh_active_users()
        self.assertEqual(p.context.llm_generate.await_count, 1)
        p.context.llm_generate.side_effect = None
        for key in p._refresh.retries:
            p._refresh.retries[key] = (1, 0)
        await p._refresh_active_users()
        self.assertEqual(cached_view(p,'11111',scene='group')['impression'], '新印象')
        self.assertFalse(p._activity_pending)

    async def test_backend_and_coalesced_fusion(self):
        p = self.p
        await self.send()
        await self.send(private=True)
        await p._refresh_active_users()
        self.assertEqual(p.context.llm_generate.await_count, 3)
        self.assertEqual(p._tags_cache['11111']['slots']['fused']['status'], 'success')
        self.assertNotIn('up_tags', p._kv)
        await p._flush()
        self.assertIn('11111',p._kv['up_tags'])

    async def test_noise_and_high_value(self):
        p = self.p
        p.config['active_refresh_messages'] = 6
        await self.send(texts=['哈哈']*10 + ['收到收到']*9)
        await p._refresh_active_users()
        self.assertNotIn('11111',p._tags_cache)
        await self.send(texts=['我最近开始学习摄影了','我打算研究人像构图','我最近在学习后期修图'])
        await p._refresh_active_users()
        self.assertEqual(p.context.llm_generate.await_count, 1)

    async def test_admin_diagnostics(self):
        p = self.p
        self.assertTrue(hasattr(p, 'refresh_diagnostics'))
        e = Event({'message_type':'private'}, text='/画像诊断 11111', group='')
        await p.refresh_diagnostics(e)
        self.assertNotIn('重试', str(e.sent))
        e = Event({'message_type':'private'}, text='/画像诊断 11111', group='')
        e.is_admin = lambda: True
        await p.refresh_diagnostics(e)
        self.assertIn('重试', str(e.sent))

    async def test_parallel_background_with_reserved_slot(self):
        p = self.p
        for qq in ('11111','22222','33333'):
            await self.send(qq)
        peak = active = 0
        async def generate(*args, **kwargs):
            nonlocal peak, active
            active += 1
            peak = max(active, peak)
            await asyncio.sleep(0.01)
            active -= 1
            return {'impression':'ok'}
        p._tag_engine.generate_llm_tags = generate
        await p._refresh_active_users()
        self.assertEqual(peak, 2)

    async def test_priority_and_fallback(self):
        p = self.p
        self.assertTrue(hasattr(p._llm_semaphore, 'priority'))
        order = []
        async def work(n):
            async with p._llm_semaphore.priority(n):
                order.append(n)
        async with p._llm_semaphore, p._llm_semaphore, p._llm_semaphore:
            tasks = [asyncio.create_task(work(n)) for n in (2, 1, 0)]
            await asyncio.sleep(0)
        await asyncio.gather(*tasks)
        self.assertEqual(order, [0,1,2])
        await self.send()
        p.config.update(llm_provider_id='first', refresh_fallback_ids='second')
        p.context.llm_generate.side_effect = [TimeoutError(), types.SimpleNamespace(completion_text='{"impression":"ok"}')]
        await p._refresh_active_users()
        self.assertEqual([c.kwargs['chat_provider_id'] for c in p.context.llm_generate.await_args_list], ['first','second'])

    async def test_model_change_requires_current_reference(self):
        import json, re
        p = self.p
        await self.send()
        async def generate(**kwargs):
            ref = re.search(r'ref=(r_\w+)', kwargs['prompt'])[1]
            return types.SimpleNamespace(completion_text=json.dumps({'impression':'稳定', 'changes':[
                {'kind':'temporary','ref':ref,'text':'关注摄影'}, {'kind':'conflict','ref':'invalid','text':'错误引用'}]}))
        p.context.llm_generate.side_effect = generate
        await p._refresh_active_users()
        s = str(cached_view(p,'11111',scene='group')['sections'])
        self.assertIn('关注摄影', s)
        self.assertNotIn('错误引用', s)

    async def test_exhausted_retries_reported(self):
        p = self.p
        await self.send()
        p.context.llm_generate.side_effect = TimeoutError()
        for _ in range(5):
            for key, (n, _) in p._refresh.retries.items():
                p._refresh.retries[key] = (n, 0)
            await p._refresh_active_users()
        self.assertEqual(p.context.llm_generate.await_count, 4)
        self.assertIn('重试已耗尽', p._refresh.diagnostics('11111'))

    async def test_incremental_changes(self):
        p = self.p
        await self.send()
        p._tag_engine.generate_llm_tags = AsyncMock(return_value={'impression':'观察','traits':['喜欢分析']})
        await p._refresh_active_users()
        self.assertIn('即时',str(cached_view(p,'11111',scene='group')['sections']))
        await self.send(texts=['第三条','第四条'])
        p._tags_cache['11111']['slots']['group']['time'] -= 1000
        p._tag_engine.generate_llm_tags.return_value = {'impression':'研究','traits':['喜欢分析','喜欢摄影']}
        await p._refresh_active_users()
        self.assertIn('喜欢摄影',str(cached_view(p,'11111',scene='group')['sections']))
