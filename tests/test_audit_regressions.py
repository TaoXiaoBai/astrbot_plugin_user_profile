import asyncio
import json
import time
import types
import unittest
from unittest.mock import AsyncMock

from account_links import active_records
from age_review_materials import collect_materials
from behavior_tracking import record_message, summarize
from scene_profiles import policy
from test_external_observations import report
from test_plugin import Event, _new_stat
import test_plugin


class AuditRegressionTests(unittest.IsolatedAsyncioTestCase):
    def plugin(self, **config):
        plugin = test_plugin.PluginTests.make_plugin(
            self, {"friend_reconcile_enabled": False, **config}
        )
        self.addAsyncCleanup(plugin.terminate)
        return plugin

    def platform_record(self, timestamp):
        return types.SimpleNamespace(
            sender_id="11111",
            created_at=timestamp,
            content={"type": "user", "message": "已归属历史"},
        )

    async def test_new_scan_respects_persisted_deletion_boundary(self):
        plugin = self.plugin()
        now = int(time.time())
        await plugin._ensure_loaded()
        plugin._mute_delete_cutoffs["11111"] = (now - 10) * 1000
        manager = types.SimpleNamespace(
            get=AsyncMock(return_value=[self.platform_record(now - 20)])
        )
        plugin.context.message_history_manager = manager
        await plugin._ensure_history_scanned("11111", event=Event({}, group="22222"))
        self.assertFalse(plugin._quotes.get("11111"))
        self.assertEqual(
            (plugin._stats.get("11111") or {}).get("platform_history_count", 0), 0
        )

    async def test_scan_never_reads_group_outside_collection_scope(self):
        plugin = self.plugin(collect_groups="33333")
        manager = types.SimpleNamespace(get=AsyncMock(return_value=[]))
        plugin.context.message_history_manager = manager
        await plugin._ensure_history_scanned("11111", event=Event({}, group="22222"))
        manager.get.assert_not_awaited()

    async def test_legacy_history_uses_structured_author_and_no_invented_time(self):
        plugin = self.plugin()
        now = int(time.time())
        history = [
            {"role": "user", "sender_id": "11111", "content": "已核实的发言"},
            {"role": "user", "content": "无法核实的发言"},
        ]
        conv = types.SimpleNamespace(
            user_id="snowluma:GroupMessage:22222",
            history=json.dumps(history),
            created_at=now - 60,
            updated_at=now,
        )
        plugin.context.conversation_manager = types.SimpleNamespace(
            get_filtered_conversations=AsyncMock(return_value=([conv], 1))
        )
        result = await plugin._scan_history("11111", event=Event({}, group="22222"))
        self.assertEqual(
            [(q["text"], q["t"]) for q in result.get("materials", [])],
            [("已核实的发言", 0)],
        )

    async def test_failed_stat_load_does_not_install_empty_snapshot(self):
        plugin = self.plugin()
        original = plugin.get_kv_data
        plugin._kv["up_stats"] = {"11111": {"g_count": 5}}

        async def reader(key, default):
            if key == "up_stats":
                raise OSError("synthetic read failure")
            return await original(key, default)

        plugin.get_kv_data = reader
        try:
            await plugin._ensure_loaded()
        except OSError:
            pass
        finally:
            plugin.get_kv_data = original
        self.assertIsNone(plugin._stats)
        await plugin._ensure_loaded()
        self.assertEqual(plugin._stats["11111"]["g_count"], 5)

    async def test_quote_retention_covers_display_and_legacy_copies(self):
        plugin = self.plugin(
            quote_retention_days=1, history_scan_enabled=False, llm_tags=False
        )
        await plugin._ensure_loaded()
        plugin._stats["11111"] = dict(_new_stat(), g_count=1, history_quotes=["旧副本"])
        plugin._quotes["11111"] = [
            {"src": "群 22222", "text": "旧摘录", "t": int(time.time()) - 90000}
        ]
        model = await plugin._build_profile_model("11111", Event({}, group="22222"))
        self.assertEqual(model["quotes"], [])
        plugin._apply_quote_retention_locked(int(time.time()))
        self.assertFalse(plugin._stats["11111"].get("history_quotes"))

    def test_group_behavior_excludes_private_night_activity(self):
        now = int(time.time())
        stats = {}
        for group in (True, False):
            record_message(
                stats,
                now,
                group=group,
                images=0,
                links=0,
                mentions=0,
                chars=9,
                night=not group,
                retention_days=90,
            )
        self.assertNotIn("夜间", summarize(stats, now, "group")["text"])
        self.assertIn("夜间1条", summarize(stats, now, "private")["text"])

    async def test_age_history_matches_current_platform_instance(self):
        plugin = self.plugin(age_protection_use_qq_age=False)
        await plugin._ensure_loaded()
        entries = [
            {"role": "user", "content": "本实例会话内容", "timestamp": int(time.time())}
        ]
        conv = types.SimpleNamespace(
            user_id="second:FriendMessage:11111", history=json.dumps(entries)
        )
        plugin.context.conversation_manager = types.SimpleNamespace(
            get_filtered_conversations=AsyncMock(return_value=([conv], 1))
        )
        materials = await collect_materials(
            plugin, "11111", Event({}, group="", platform="second"), admin_review=False
        )
        self.assertIn("本实例会话内容", [item["text"] for item in materials])

    async def test_age_versions_do_not_cross_admin_and_current_modes(self):
        plugin = self.plugin(
            age_protection_use_qq_age=False,
            history_scan_enabled=False,
            age_protection_provider_id="mock",
        )
        entered, release = asyncio.Event(), asyncio.Event()

        async def respond(**kwargs):
            if '"assessment_mode": "current_message"' in kwargs["prompt"]:
                entered.set()
                await release.wait()
            return types.SimpleNamespace(
                completion_text=json.dumps(
                    dict(
                        status="unknown",
                        suspected_minor=False,
                        minor_confidence=0,
                        decision_eligible=False,
                        identity_conflict=False,
                        evidence=[],
                    )
                )
            )

        plugin.context.llm_generate = respond
        group = Event({"message_type": "group"}, group="22222", text="普通发言")
        admin = Event({"message_type": "private"}, group="", sender="33333")
        admin.is_admin = lambda: True
        task = asyncio.create_task(plugin.assess_age_protection("11111", group))
        try:
            await asyncio.wait_for(entered.wait(), 2)
            await plugin.review_age_protection("11111", admin)
        finally:
            release.set()
        result = await task
        self.assertNotIn(
            "assessment_superseded", result["diagnostics"]["decision"]["reasons"]
        )

    async def test_yellow_enforcement_only_uses_current_policy_ledger(self):
        plugin = self.plugin(yellow_badge_auto_ban_enabled=True)
        now = int(time.time())
        await plugin._ensure_loaded()
        tools = types.SimpleNamespace(
            config={"ban_list": []}, set_temporary_safety_ban=AsyncMock()
        )
        plugin.context.get_registered_star = lambda _: types.SimpleNamespace(
            star_cls=tools
        )
        events = []
        for index in range(3):
            ref = f"r_{index:024d}"
            events.append(
                dict(
                    dimension="fraud",
                    subject="self",
                    severity="severe",
                    confidence=0.9,
                    episode_id=ref,
                    evidence_refs=[ref],
                    observed_at=now - 150000 + index * 5000,
                )
            )
        expected = list(policy(plugin))
        plugin._tags_cache["11111"] = {
            "slots": {
                "group": {
                    "policy": expected,
                    "status": "success",
                    "tags": [{"tag": "scam_suspect", "confidence": 0.9}],
                }
            },
            "risk_evidence": {
                "group": {"policy": [expected[0], False, False], "events": events}
            },
        }
        await plugin._maybe_auto_ban_yellow_badge("11111", Event({}, group="22222"))
        tools.set_temporary_safety_ban.assert_not_awaited()

    async def test_batch_reports_source_failure_not_success(self):
        plugin = self.plugin()
        plugin.context.conversation_manager = types.SimpleNamespace(
            get_filtered_conversations=AsyncMock(
                side_effect=OSError("synthetic read failure")
            )
        )
        event = Event({}, group="", text="/画像扫描 11111")
        event.is_admin = lambda: True
        await plugin.history_scan_command(event)
        self.assertIn("失败 1 人", str(event.sent))

    def test_account_link_does_not_follow_new_ban(self):
        now = int(time.time())
        old = {"target_qq": "11111", "time": now - 400, "ban_time": now - 600}
        current = {"user_id": "11111", "ban_time": now - 50}
        self.assertEqual(active_records([old], [current], now, 7, lambda *_: True), [])

    async def test_external_does_not_record_evidence_before_deletion(self):
        plugin = self.plugin(external_observation_enable=True, llm_tags=False)
        await plugin._ensure_loaded()
        incoming = report()
        incoming["evidence"][0]["time"] -= 1
        plugin._mute_delete_cutoffs[incoming["qq"]] = int(time.time() * 1000)
        result = await plugin.request_external_observation(incoming)
        self.assertEqual(result["status"], "deleted")
        self.assertNotIn(incoming["qq"], plugin._stats)

    async def test_age_history_filters_messages_before_deletion(self):
        plugin = self.plugin(age_protection_use_qq_age=False)
        await plugin._ensure_loaded()
        now = int(time.time())
        plugin._mute_delete_cutoffs["11111"] = (now - 10) * 1000
        entries = [
            {"role": "user", "content": "旧会话内容", "timestamp": now - 20},
            {"role": "user", "content": "新会话内容", "timestamp": now - 5},
        ]
        conv = types.SimpleNamespace(
            user_id="snowluma:FriendMessage:11111", history=json.dumps(entries)
        )
        plugin.context.conversation_manager = types.SimpleNamespace(
            get_filtered_conversations=AsyncMock(return_value=([conv], 1))
        )
        materials = await collect_materials(
            plugin, "11111", Event({}, group=""), admin_review=True
        )
        self.assertEqual([item["text"] for item in materials], [])
        event = Event({"message_type": "private"}, group="", sender="33333")
        event.is_admin = lambda: True
        materials = await collect_materials(plugin, "11111", event, admin_review=True)
        self.assertEqual([item["text"] for item in materials], ["新会话内容"])

    def test_yellow_evidence_merges_overlapping_episode_refs(self):
        from yellow_badge import severe_violations

        now = int(time.time())
        a, b, c = (f"r_{i:024d}" for i in range(3))
        events = [
            dict(
                dimension="fraud",
                subject="self",
                severity="severe",
                confidence=0.9,
                episode_id=episode,
                evidence_refs=refs,
                observed_at=now - 90000,
            )
            for episode, refs in [(a, [a, b]), (b, [b, c]), (c, [c])]
        ]
        current = [5, True, True]
        root = {"risk_evidence": {"group": {"policy": current, "events": events}}}
        view = {"scene": "group", "tags": [{"tag": "scam_suspect", "confidence": 0.9}]}
        self.assertEqual(
            len(
                severe_violations(
                    view, root, now, 0.6, 7 * 86400, expected_policy=current
                )
            ),
            1,
        )

    def test_external_context_changes_analysis_fingerprint(self):
        from profile_core import build_material_fingerprint

        quote = {
            "src": "群 22222",
            "t": 1000,
            "text": "同一原话",
            "external_observation": True,
        }
        first = dict(quote, external_context=[{"sender_id": "11111", "text": "语境一"}])
        second = dict(
            quote, external_context=[{"sender_id": "11111", "text": "语境二"}]
        )
        self.assertNotEqual(
            build_material_fingerprint([first], "mock", 1),
            build_material_fingerprint([second], "mock", 1),
        )

    async def test_legacy_search_reads_only_metadata_for_uncollected_groups(self):
        plugin = self.plugin(collect_groups="33333")
        denied = types.SimpleNamespace(
            user_id="snowluma:GroupMessage:22222", cid="denied"
        )
        manager = types.SimpleNamespace(
            get_filtered_conversations=AsyncMock(return_value=([denied], 1)),
            get_conversation=AsyncMock(),
        )
        plugin.context.conversation_manager = manager
        await plugin._ensure_history_scanned("11111", event=Event({}, group="22222"))
        self.assertFalse(
            manager.get_filtered_conversations.await_args.kwargs["include_history"]
        )
        manager.get_conversation.assert_not_awaited()

    async def test_scoped_legacy_read_failure_retries_the_same_nonfinal_page(self):
        plugin = self.plugin(
            collect_groups="22222", history_scan_pages=1, history_scan_page_size=1
        )
        origin = "snowluma:GroupMessage:22222"
        conv = types.SimpleNamespace(user_id=origin, cid="offline-conversation")
        restored = types.SimpleNamespace(
            user_id=origin,
            history=json.dumps(
                [
                    {
                        "role": "user",
                        "sender_id": "11111",
                        "timestamp": 100,
                        "content": "恢复后读取的摘录",
                    }
                ]
            ),
        )
        manager = types.SimpleNamespace(
            get_filtered_conversations=AsyncMock(return_value=([conv], 4)),
            get_conversation=AsyncMock(
                side_effect=[OSError("offline read failure"), restored]
            ),
        )
        plugin.context.conversation_manager = manager
        await plugin._ensure_loaded()
        plugin._stats["11111"] = dict(_new_stat(), history_next_page=2)
        await plugin._ensure_history_scanned("11111", force=True, restart=False)
        self.assertEqual(plugin._stats["11111"]["history_next_page"], 2)
        self.assertFalse(plugin._stats["11111"]["history_complete"])
        await plugin._ensure_history_scanned("11111", force=True, restart=False)
        self.assertEqual(
            [
                call.kwargs["page"]
                for call in manager.get_filtered_conversations.await_args_list
            ],
            [2, 2],
        )
        self.assertEqual(plugin._stats["11111"]["history_next_page"], 3)
        self.assertEqual(
            [quote["text"] for quote in plugin._quotes["11111"]], ["恢复后读取的摘录"]
        )

    def test_bounded_grounded_evidence_preserves_connectivity_limit_in_ledger(self):
        from risk_dimensions import merge_events, sanitize_events
        from yellow_badge import severe_violations

        now = int(time.time())
        refs = [f"r_{i:024d}" for i in range(9)]
        materials = {ref: {"observed_at": now - 90000} for ref in refs}
        item = dict(
            dimension="fraud",
            subject="self",
            severity="severe",
            confidence=0.9,
            episode_id=refs[0],
            evidence_refs=refs,
        )
        grounded = sanitize_events([item], materials)
        ledger = merge_events([], grounded, now)
        self.assertEqual(len(ledger[0]["evidence_refs"]), 8)
        self.assertTrue(ledger[0]["connectivity_limited"])
        current = [5, True, True]
        root = {"risk_evidence": {"group": {"policy": current, "events": ledger}}}
        view = {"scene": "group", "tags": [{"tag": "scam_suspect", "confidence": 0.9}]}
        self.assertEqual(
            severe_violations(view, root, now, 0.6, 7 * 86400, expected_policy=current),
            [],
        )

    def test_account_link_uses_stable_ban_id_when_available(self):
        from account_links import detect, merge_records

        now = int(time.time())
        original = {"user_id": "11111", "ban_time": now - 10, "ban_id": "original-ban"}
        current = dict(original, ban_id="another-ban")
        active = lambda *_: True
        records = merge_records(
            [],
            detect("继续上次的话题", "22222", {}, {}, [original], now, "", 7, active),
        )
        self.assertEqual(len(records), 1)
        self.assertEqual(active_records(records, [current], now, 7, active), [])
        matched = active_records(
            records, [dict(original, ban_time=now - 9)], now, 7, active
        )
        self.assertEqual(len(matched), 1)
        self.assertNotIn("ban_id", matched[0])

    async def test_removed_group_does_not_supply_enforcement_before_or_after_refresh(
        self,
    ):
        await self._assert_enforcement_scope_change(private=False)

    async def test_disabled_private_does_not_supply_enforcement_before_or_after_refresh(
        self,
    ):
        await self._assert_enforcement_scope_change(private=True)

    async def _assert_enforcement_scope_change(self, *, private):
        import re

        plugin = self.plugin(
            history_scan_enabled=False,
            llm_provider_id="offline",
            cross_scene_link_enabled=private,
            collect_groups="22222,33333",
            yellow_badge_auto_ban_enabled=True,
            yellow_badge_auto_ban_min_events=2,
        )
        await plugin._ensure_loaded()
        tools = types.SimpleNamespace(
            config={"ban_list": []}, set_temporary_safety_ban=AsyncMock()
        )
        plugin.context.get_registered_star = lambda _: types.SimpleNamespace(
            star_cls=tools
        )
        now = int(time.time())
        excluded = "私聊" if private else "群 33333"
        plugin._quotes["11111"] = [
            {"t": now - 180000, "src": excluded, "text": "将排除的材料甲"},
            {"t": now - 90000, "src": excluded, "text": "将排除的材料乙"},
            {"t": now - 1000, "src": "群 22222", "text": "保留的材料"},
        ]

        async def offline_model(**kwargs):
            refs = re.findall(r"\[ref=(r_[a-f0-9]{24});", kwargs["prompt"])
            tags = (
                [
                    dict(
                        tag="scam_suspect",
                        subject="self",
                        confidence=0.95,
                        reason="离线夹具",
                        evidence_refs=refs[:1],
                    )
                ]
                if refs
                else []
            )
            return types.SimpleNamespace(
                completion_text=json.dumps(
                    dict(
                        tags=tags,
                        impression="离线画像",
                        risk_events=[
                            dict(
                                dimension="fraud",
                                subject="self",
                                severity="severe",
                                confidence=0.95,
                                episode_id=ref,
                                evidence_refs=[ref],
                            )
                            for ref in refs
                        ],
                    )
                )
            )

        plugin.context.llm_generate = AsyncMock(side_effect=offline_model)
        event = Event({}, group="" if private else "22222")
        await plugin.get_profile_tags_with_score("11111", event)
        original_scope = policy(plugin)
        self.assertGreaterEqual(
            len(
                plugin._tags_cache["11111"]["risk_evidence"][
                    "private" if private else "group"
                ]["events"]
            ),
            2,
        )
        plugin.config["collect_groups"] = "33333，22222 22222"
        self.assertEqual(policy(plugin), original_scope)
        count_before = plugin.context.llm_generate.await_count
        await plugin.get_profile_tags_with_score("11111", event)
        self.assertEqual(plugin.context.llm_generate.await_count, count_before)
        await plugin._maybe_auto_ban_yellow_badge("11111", event)
        tools.set_temporary_safety_ban.assert_awaited_once()
        tools.set_temporary_safety_ban.reset_mock()
        if private:
            plugin.config["collect_private"] = False
        else:
            plugin.config["collect_groups"] = "22222"
        await plugin._maybe_auto_ban_yellow_badge("11111", event)
        tools.set_temporary_safety_ban.assert_not_awaited()
        plugin.context.llm_generate.reset_mock()
        await plugin.get_profile_tags_with_score("11111", event)
        self.assertTrue(plugin.context.llm_generate.await_count)
        self.assertNotIn(
            "将排除的材料", str(plugin.context.llm_generate.await_args_list)
        )
        await plugin._maybe_auto_ban_yellow_badge("11111", event)
        tools.set_temporary_safety_ban.assert_not_awaited()
        self.assertEqual(
            len(plugin._tags_cache["11111"]["risk_evidence"]["group"]["events"]), 1
        )

    async def test_scope_unknown_legacy_ledger_cannot_enforce(self):
        from yellow_badge import severe_violations

        plugin = self.plugin()
        now = int(time.time())
        ref = "r_" + "0" * 24
        ledger = {
            "risk_evidence": {
                "group": {
                    "policy": list(policy(plugin))[:3],
                    "events": [
                        dict(
                            dimension="fraud",
                            subject="self",
                            severity="severe",
                            confidence=0.95,
                            episode_id=ref,
                            evidence_refs=[ref],
                            observed_at=now - 90000,
                        ),
                    ],
                }
            }
        }
        view = {"scene": "group", "tags": [{"tag": "scam_suspect", "confidence": 0.9}]}
        self.assertEqual(
            severe_violations(
                view, ledger, now, 0.6, 7 * 86400, expected_policy=list(policy(plugin))
            ),
            [],
        )

    def _offline_ban_tools(self, plugin):
        entries = []
        tools = types.SimpleNamespace(config={"ban_list": entries})
        plugin.context.get_registered_star = lambda _: types.SimpleNamespace(
            star_cls=tools
        )
        return entries

    def _mark_long_banned(self, entries):
        entries.append(
            {
                "user_id": "11111",
                "ban_time": int(time.time()) - 31 * 86400,
                "duration": -1,
            }
        )

    async def _wait_for_model_flight(self, flights):
        async def ready():
            while not flights:
                await asyncio.sleep(0)

        await asyncio.wait_for(ready(), 2)

    async def test_external_queue_rechecks_long_ban_after_model_semaphore(self):
        plugin = self.plugin(
            external_observation_enable=True,
            llm_provider_id="offline",
            llm_max_concurrency=1,
        )
        entries = self._offline_ban_tools(plugin)
        plugin.context.llm_generate = AsyncMock(
            return_value=types.SimpleNamespace(completion_text='{"impression":"离线"}')
        )
        async with plugin._llm_semaphore:
            self.assertEqual(
                (await plugin.request_external_observation(report()))["status"],
                "queued",
            )
            await self._wait_for_model_flight(plugin._tag_flights)
            self._mark_long_banned(entries)
        await asyncio.wait_for(plugin._external_observation_queue.join(), 2)
        plugin.context.llm_generate.assert_not_awaited()
        self.assertFalse(plugin._tag_flights)
        self.assertNotIn("up_tags", plugin._kv)

    async def test_external_queue_discards_model_return_after_long_ban(self):
        plugin = self.plugin(
            external_observation_enable=True, llm_provider_id="offline"
        )
        entries = self._offline_ban_tools(plugin)

        async def offline_model(**kwargs):
            self._mark_long_banned(entries)
            return types.SimpleNamespace(completion_text='{"impression":"离线"}')

        plugin.context.llm_generate = AsyncMock(side_effect=offline_model)
        self.assertEqual(
            (await plugin.request_external_observation(report()))["status"], "queued"
        )
        await asyncio.wait_for(plugin._external_observation_queue.join(), 2)
        plugin.context.llm_generate.assert_awaited_once()
        self.assertFalse(plugin._tag_flights)
        self.assertNotIn("up_tags", plugin._kv)
        self.assertFalse((plugin._tags_cache.get("11111") or {}).get("slots"))

    async def test_age_queue_rechecks_long_ban_after_model_semaphore(self):
        plugin = self.plugin(
            age_protection_provider_id="offline",
            age_protection_use_qq_age=False,
            history_scan_enabled=False,
            llm_max_concurrency=1,
        )
        entries = self._offline_ban_tools(plugin)
        plugin.context.llm_generate = AsyncMock(
            return_value=types.SimpleNamespace(completion_text="{}")
        )
        async with plugin._age_semaphore:
            task = asyncio.create_task(
                plugin.assess_age_protection("11111", Event({}, text="离线评估"))
            )
            await self._wait_for_model_flight(plugin._age_flights)
            self._mark_long_banned(entries)
        outcome = await asyncio.wait_for(task, 2)
        self.assertFalse(outcome["decision_eligible"])
        plugin.context.llm_generate.assert_not_awaited()
        self.assertFalse(plugin._age_flights)
        self.assertNotIn("up_tags", plugin._kv)

    async def test_age_queue_discards_model_return_after_long_ban(self):
        plugin = self.plugin(
            age_protection_provider_id="offline",
            age_protection_use_qq_age=False,
            history_scan_enabled=False,
        )
        entries = self._offline_ban_tools(plugin)

        async def offline_model(**kwargs):
            self._mark_long_banned(entries)
            return types.SimpleNamespace(completion_text="{}")

        plugin.context.llm_generate = AsyncMock(side_effect=offline_model)
        outcome = await plugin.assess_age_protection(
            "11111", Event({}, text="离线评估")
        )
        self.assertFalse(outcome["decision_eligible"])
        plugin.context.llm_generate.assert_awaited_once()
        self.assertFalse(plugin._age_flights)
        self.assertNotIn("up_tags", plugin._kv)
        self.assertNotIn("11111", plugin._tags_cache)

    async def test_external_queue_rechecks_long_ban_after_waiting_for_store_lock(self):
        plugin = self.plugin(
            external_observation_enable=True, llm_provider_id="offline"
        )
        entries = self._offline_ban_tools(plugin)
        plugin.context.llm_generate = AsyncMock(
            return_value=types.SimpleNamespace(completion_text='{"impression":"离线"}')
        )
        self.assertEqual(
            (await plugin.request_external_observation(report()))["status"], "queued"
        )
        async with plugin._store_lock:

            async def waiting():
                while not plugin._store_lock._waiters:
                    await asyncio.sleep(0)

            await asyncio.wait_for(waiting(), 2)
            self._mark_long_banned(entries)
        await asyncio.wait_for(plugin._external_observation_queue.join(), 2)
        plugin.context.llm_generate.assert_not_awaited()
        self.assertFalse(plugin._tag_flights)
        self.assertNotIn("11111", plugin._tags_cache)

    async def test_age_long_ban_does_not_return_or_replace_cached_result(self):
        plugin = self.plugin(
            age_protection_provider_id="offline",
            age_protection_use_qq_age=False,
            history_scan_enabled=False,
        )
        entries = self._offline_ban_tools(plugin)
        response = '{"status":"unknown","suspected_minor":false,"minor_confidence":0,"decision_eligible":false,"identity_conflict":false,"evidence":[]}'
        plugin.context.llm_generate = AsyncMock(
            return_value=types.SimpleNamespace(completion_text=response)
        )
        event = Event({}, text="离线评估")
        await plugin.assess_age_protection("11111", event)
        cached = plugin._kv["up_tags"]
        self.assertTrue(
            (await plugin.assess_age_protection("11111", event))["cache_hit"]
        )
        self._mark_long_banned(entries)
        outcome = await plugin.assess_age_protection("11111", event)
        self.assertFalse(outcome["cache_hit"])
        self.assertEqual(plugin._kv["up_tags"], cached)
        self.assertFalse(plugin._age_flights)
        entries.clear()
        self.assertTrue(
            (await plugin.assess_age_protection("11111", event))["cache_hit"]
        )
        plugin.context.llm_generate.assert_awaited_once()
