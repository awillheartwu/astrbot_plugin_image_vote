import asyncio
import json
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace

from main import ImageVotePlugin
from src.models import Candidate, Session, SessionStatus


class FakeContext:
    def get_config(self):
        return {"input_root": "./projects", "output_root": "./reports"}


class TempContext:
    """把 input_root / output_root 指到临时目录，避免测试写进仓库。"""

    def __init__(self, root):
        self._root = Path(root)

    def get_config(self):
        return {
            "input_root": str(self._root / "projects"),
            "output_root": str(self._root / "reports"),
        }


class FakeEvent:
    def __init__(self, text):
        self.message_str = text

    def plain_result(self, text):
        return text


class SelfMessageEvent:
    """机器人自己发出的消息：self_id 与发送者一致。"""

    def __init__(self):
        self.message_str = "3"
        self.message_obj = SimpleNamespace(
            self_id="999",
            message_id="m1",
            group_id="g1",
            sender=SimpleNamespace(user_id="999", nickname="bot"),
        )

    def get_group_id(self):
        return "g1"

    def get_sender_id(self):
        return "999"

    def get_sender_name(self):
        return "bot"


class AdminEvent(FakeEvent):
    def is_admin(self):
        return True

    def get_group_id(self):
        return "g1"


class MainTest(unittest.TestCase):
    def test_running_application_uses_new_report_settings_without_changing_session_scale(self):
        from unittest.mock import AsyncMock
        async def scenario(root):
            plugin=ImageVotePlugin(TempContext(root))
            await plugin.store.initialize()
            export_from_running_application=plugin.application._generate_report
            session=Session('snapshot','SNAP','g','umo','demo',str(root),score_max=4)
            plugin._apply_config({'input_root':str(root/'projects'),'output_root':str(root/'reports'),
                                  'score_max':10,'report_mode':'single_html','report_image_quality':60})
            generator=SimpleNamespace(generate_single_html=AsyncMock(return_value=root/'report'))
            plugin.application.report_generator=generator
            await export_from_running_application(session,[],object())
            generator.generate_single_html.assert_awaited_once()
            self.assertEqual(generator.generate_single_html.call_args.args[0].score_max,4)
            self.assertEqual(plugin.application.image_processor.quality,60)
            await plugin.terminate()
        with tempfile.TemporaryDirectory() as directory:
            asyncio.run(scenario(Path(directory)))

    def test_command_parser_preserves_project_name_spaces(self):
        self.assertEqual(ImageVotePlugin._parse_command("/vote check My Project"), ("check", "My Project"))
        self.assertEqual(ImageVotePlugin._parse_command("My Project"), ("start", "My Project"))

    def test_command_parser_accepts_text_without_leading_slash(self):
        """AstrBot 会把消息开头的 / 去掉再交给命令处理器。"""
        self.assertEqual(ImageVotePlugin._parse_command("vote list"), ("list", ""))
        self.assertEqual(ImageVotePlugin._parse_command("vote check sample"), ("check", "sample"))
        self.assertEqual(ImageVotePlugin._parse_command("vote sample"), ("start", "sample"))
        self.assertEqual(ImageVotePlugin._parse_command("vote"), ("", ""))
        self.assertEqual(ImageVotePlugin._parse_command("/vote"), ("", ""))

    def test_send_command_requires_admin_and_delegates_selector(self):
        async def scenario(root):
            plugin = ImageVotePlugin(TempContext(root))
            await plugin.store.initialize()
            calls = []

            async def send_report(group_id, selector):
                calls.append((group_id, selector))
                return Session(
                    "s1", "OLD1", "g1", "umo", "demo", "/tmp/demo",
                    status=SessionStatus.COMPLETED,
                )

            plugin.application.send_report = send_report
            member_event = FakeEvent("/vote send OLD1")
            member_event.get_group_id = lambda: "g1"
            denied = [item async for item in plugin.vote_command(member_event)]
            self.assertIn("管理员", denied[0])
            self.assertEqual(calls, [])

            sent = [item async for item in plugin.vote_command(AdminEvent("/vote send old1"))]
            self.assertIn("报告已发送到本群", sent[0])
            self.assertEqual(calls, [("g1", "old1")])

            usage = [item async for item in plugin.vote_command(AdminEvent("/vote send OLD1 extra"))]
            self.assertIn("用法", usage[0])
            self.assertEqual(calls, [("g1", "old1")])
            await plugin.terminate()

        with tempfile.TemporaryDirectory() as directory:
            asyncio.run(scenario(Path(directory)))

    def test_list_command_is_an_async_generator_response(self):
        async def scenario():
            plugin = ImageVotePlugin(FakeContext())
            replies = [item async for item in plugin.vote_command(FakeEvent("/vote list"))]
            self.assertEqual(len(replies), 1)
            self.assertIn("暂无项目", replies[0])

        asyncio.run(scenario())

    def test_register_unregister_and_projects_commands(self):
        async def scenario(root):
            deep = root / "deep" / "人物图"
            deep.mkdir(parents=True)
            plugin = ImageVotePlugin(TempContext(root))

            denied = [item async for item in plugin.vote_command(FakeEvent("/vote projects"))]
            self.assertIn("管理员", denied[0])

            registered = [
                item async for item in plugin.vote_command(AdminEvent("/vote register 海滨之家 %s" % deep))
            ]
            self.assertIn("已登记：海滨之家", registered[0])

            listing = [item async for item in plugin.vote_command(AdminEvent("/vote projects"))]
            self.assertIn("海滨之家", listing[0])
            self.assertIn(str(deep), listing[0])

            merged = [item async for item in plugin.vote_command(AdminEvent("/vote list"))]
            self.assertIn("注册项目：海滨之家", merged[0])

            removed = [item async for item in plugin.vote_command(AdminEvent("/vote unregister 海滨之家"))]
            self.assertIn("已取消登记", removed[0])

        with tempfile.TemporaryDirectory() as directory:
            asyncio.run(scenario(Path(directory)))

    def test_reloadconfig_reports_effective_values(self):
        async def scenario(root):
            plugin = ImageVotePlugin(TempContext(root))
            await plugin.store.initialize()

            replies = [item async for item in plugin.vote_command(AdminEvent("/vote reloadconfig"))]
            self.assertIn("已重新读取配置", replies[0])
            self.assertIn("发送间隔：20 秒", replies[0])
            self.assertIn("报告模式：directory", replies[0])

            denied = [item async for item in plugin.vote_command(FakeEvent("/vote reloadconfig"))]
            self.assertIn("管理员", denied[0])

        with tempfile.TemporaryDirectory() as directory:
            asyncio.run(scenario(Path(directory)))

    def test_config_file_wins_over_stale_instance_attribute(self):
        async def scenario(root):
            plugin = ImageVotePlugin(TempContext(root))
            await plugin.store.initialize()
            plugin.config = {"default_interval_seconds": 20}
            config_file = (
                Path(plugin.store.database_path).parent.parent
                / "config"
                / "astrbot_plugin_image_vote_config.json"
            )
            config_file.parent.mkdir(parents=True, exist_ok=True)
            config_file.write_text(
                json.dumps({"default_interval_seconds": 5, "report_mode": "single_html"}), encoding="utf-8"
            )

            plugin._ensure_config()
            self.assertEqual(plugin.settings.default_interval_seconds, 5)
            self.assertEqual(plugin.settings.report_mode, "single_html")
            self.assertIn("配置文件", plugin._config_source)

        with tempfile.TemporaryDirectory() as directory:
            asyncio.run(scenario(Path(directory)))

    def test_start_command_requires_group_context(self):
        async def scenario():
            plugin = ImageVotePlugin(FakeContext())
            replies = [item async for item in plugin.vote_command(FakeEvent("/vote demo"))]
            self.assertEqual(replies, ["该插件只支持 QQ 群消息。"])

        asyncio.run(scenario())

    def test_active_candidate_prefers_last_successful_send(self):
        candidates = [
            Candidate("c1", "s1", 1, "1.png", "1.png", "One", None, 1),
            Candidate("c2", "s1", 2, "2.png", "2.png", "Two", None, 1),
            Candidate("c3", "s1", 3, "3.png", "3.png", "Three", None, 1),
        ]
        session = Session(
            "s1", "A7F3", "g1", "umo", "demo", "/tmp/demo", SessionStatus.RUNNING,
            candidate_count=3, active_candidate_id="c1", current_index=3,
        )
        self.assertEqual(ImageVotePlugin._active_candidate(session, candidates).id, "c1")
        session.active_candidate_id = None
        self.assertEqual(ImageVotePlugin._active_candidate(session, candidates).id, "c3")

    def test_self_messages_are_ignored(self):
        async def scenario():
            plugin = ImageVotePlugin(FakeContext())
            self.assertIsNone(await plugin.on_group_message(SelfMessageEvent()))

        asyncio.run(scenario())

    def test_finalizing_sessions_stop_processing_group_messages(self):
        class ChatEvent:
            message_str = "10"
            unified_msg_origin = "umo"

            def get_group_id(self):
                return "g1"

            def get_sender_id(self):
                return "u1"

        async def scenario(root):
            plugin = ImageVotePlugin(TempContext(root))
            await plugin.store.initialize()
            session = Session(
                "s1", "A7F3", "g1", "umo", "demo", "/tmp/demo", SessionStatus.FINALIZING, candidate_count=1,
            )
            await plugin.store.save_session(session)
            calls = []
            original = plugin.store.list_candidates

            async def counting(session_id):
                calls.append(session_id)
                return await original(session_id)

            plugin.store.list_candidates = counting
            self.assertIsNone(await plugin.on_group_message(ChatEvent()))
            self.assertEqual(calls, [], "结算中的场次不应再读候选、记票")

            session.status = SessionStatus.PAUSED
            await plugin.store.save_session(session)
            plugin._session_probe_cache.clear()
            await plugin.on_group_message(ChatEvent())
            self.assertEqual(calls, ["s1"], "暂停场次仍要收票")
            await plugin.store.close()

        with tempfile.TemporaryDirectory() as directory:
            asyncio.run(scenario(Path(directory)))

    def test_idle_group_messages_skip_repeated_store_queries(self):
        class ChatEvent:
            message_str = "3"

            def get_group_id(self):
                return "g1"

            def get_sender_id(self):
                return "u1"

        async def scenario(root):
            plugin = ImageVotePlugin(TempContext(root))
            await plugin.store.initialize()
            calls = []
            original = plugin.store.latest_session_for_group

            async def counting(group_id):
                calls.append(group_id)
                return await original(group_id)

            plugin.store.latest_session_for_group = counting
            for _ in range(5):
                self.assertIsNone(await plugin.on_group_message(ChatEvent()))
            self.assertEqual(len(calls), 1, "无场次的群应只查一次库")
            await plugin.store.close()

        with tempfile.TemporaryDirectory() as directory:
            asyncio.run(scenario(Path(directory)))

    def test_groups_outside_allowlist_do_not_touch_the_store(self):
        class ChatEvent:
            message_str = "闲聊"

            def get_group_id(self):
                return "g-other"

            def get_sender_id(self):
                return "u1"

        class WhitelistContext(TempContext):
            def get_config(self):
                config = dict(super().get_config())
                config["allowed_group_ids"] = ["g-allowed"]
                return config

        async def scenario(root):
            plugin = ImageVotePlugin(WhitelistContext(root))
            await plugin.store.initialize()
            calls = []
            original = plugin.store.latest_session_for_group

            async def counting(group_id):
                calls.append(group_id)
                return await original(group_id)

            plugin.store.latest_session_for_group = counting
            self.assertIsNone(await plugin.on_group_message(ChatEvent()))
            self.assertEqual(calls, [])
            await plugin.store.close()

        with tempfile.TemporaryDirectory() as directory:
            asyncio.run(scenario(Path(directory)))

    def test_control_replies_describe_the_action(self):
        async def scenario(root):
            plugin = ImageVotePlugin(TempContext(root))
            await plugin.store.initialize()
            session = Session(
                "s1", "A1B2C3D4", "g1", "umo", "海滨之家", "/pictures/x", SessionStatus.RUNNING,
                candidate_count=19, current_index=7, character_count=2, active_character="Elis",
            )
            await plugin.store.save_session(session)
            await plugin.store.save_candidates([
                Candidate("c%d" % index, "s1", index, "a.png", "a.png", "Alice-%d" % index, index, 1,
                          character="Alice")
                for index in range(1, 5)
            ] + [
                Candidate("c%d" % index, "s1", index, "b.png", "b.png", "Elis-%d" % index, index, 1,
                          character="Elis")
                for index in range(5, 12)
            ])
            paused = await plugin._control_reply("pause", session)
            self.assertIn("已暂停：海滨之家", paused)
            self.assertIn("进度：7 / 19 张（第 2/2 位人物 · 该人物第 3/7 张）", paused)
            self.assertIn("当前人物：Elis（已收 0 票）", paused)
            self.assertIn("/vote resume", paused)
            self.assertIn("项目：海滨之家 · Session：A1B2C3D4 · 状态：轮播中", paused)

            resumed = await plugin._control_reply("resume", session)
            self.assertIn("已继续：海滨之家", resumed)
            self.assertIn("从第 8 张接着发送", resumed)

            finished = await plugin._control_reply("finish", session)
            self.assertIn("已请求提前结束", finished)
            self.assertIn("按现有票数结算", finished)

            stopped = await plugin._control_reply("stop", session)
            self.assertIn("已取消本次投票", stopped)
            self.assertIn("/vote export", stopped)
            await plugin.store.close()

        with tempfile.TemporaryDirectory() as directory:
            asyncio.run(scenario(Path(directory)))

    def test_control_command_without_session_replies_clearly(self):
        async def scenario(root):
            plugin = ImageVotePlugin(TempContext(root))
            await plugin.store.initialize()
            replies = [item async for item in plugin.vote_command(AdminEvent("/vote pause"))]
            self.assertIn("当前群没有进行中的投票", replies[0])
            replies = [item async for item in plugin.vote_command(AdminEvent("/vote resume"))]
            self.assertIn("可恢复", replies[0])

        with tempfile.TemporaryDirectory() as directory:
            asyncio.run(scenario(Path(directory)))

    def test_voter_name_prefers_group_card_over_nickname(self):
        from src.astrbot_compat import get_sender_display_name

        def event(card, nickname, with_raw=True):
            sender = SimpleNamespace(user_id="u1", nickname=nickname, card=card)
            message_obj = SimpleNamespace(sender=sender)
            if with_raw:
                message_obj.raw_message = {"sender": {"user_id": "u1", "nickname": nickname, "card": card}}
            # AstrBot 的 get_sender_name 是 card or nickname
            return SimpleNamespace(message_obj=message_obj, get_sender_name=lambda: card or nickname)

        # 真实场景：群名片"雾舞(朱红轻飞溅)"、昵称"雾舞骛坞雾吾屋"，报告要显示群名片
        self.assertEqual(get_sender_display_name(event("雾舞(朱红轻飞溅)", "雾舞骛坞雾吾屋")), "雾舞(朱红轻飞溅)")
        self.assertEqual(get_sender_display_name(event("", "黑白星")), "黑白星")
        self.assertEqual(get_sender_display_name(event(None, "黑白星")), "黑白星")
        self.assertEqual(get_sender_display_name(event("。", "黑白星", with_raw=False)), "。")


class DefaultDataLayoutTest(unittest.IsolatedAsyncioTestCase):
    async def test_blank_output_resolves_under_plugin_data_without_moving_custom_path(self):
        from unittest.mock import patch
        with tempfile.TemporaryDirectory() as d:
            root=Path(d)
            with patch('main.get_plugin_data_dir',return_value=root/'plugin'):
                plugin=ImageVotePlugin(TempContext(root),{'input_root':str(root/'images'),'output_root':''})
                self.assertEqual(Path(plugin.settings.output_root),root/'plugin'/'reports')
                plugin._apply_config({'input_root':str(root/'images'),'output_root':str(root/'custom')})
                self.assertEqual(Path(plugin.settings.output_root),root/'custom')
                self.assertEqual(Path(plugin.store.database_path).parent,root/'plugin')
