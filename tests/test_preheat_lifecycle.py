"""Exercise chat preheat against the real scanner, catalogue and session store."""
import asyncio
import tempfile
import threading
import unittest
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from src.application import VoteApplication
from src.config import VoteConfig
from src.models import SessionStatus
from src.persistence import SQLiteStore
from src.preheat_command import PreheatCommand
from src.preheat_service import PreheatService
from src.project_registry import ProjectRegistry
from src.project_service import ProjectService
from src.session_manager import SessionManager
from src.vote_collector import VoteRouter


class PreheatLifecycleTest(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()
        self.project = self.root / "input" / "demo"
        self.project.mkdir(parents=True)
        self.image = self.project / "screenshot0001 - Ada - abcdef.png"
        self.image.write_bytes(b"fixture")
        registry = ProjectRegistry(self.root / "projects.json")
        registry.register("alias", self.project)
        self.config = VoteConfig.from_mapping({
            "input_root": str(self.project.parent), "output_root": str(self.root / "out"),
        })
        self.connector = AsyncMock()
        self.connector.match.return_value = {"items": [{"workId": "w1"}]}
        self.connector.characters.return_value = {
            "work": {"workId": "w1"},
            "characters": [{"characterId": "c1", "name": "Ada"}],
        }
        connector = patch("src.preheat_service.ExternalConnector", return_value=self.connector)
        connector.start()
        self.addCleanup(connector.stop)
        await self.boot()

    async def boot(self):
        self.store = SQLiteStore(self.root / "state.db")
        await self.store.initialize()
        self.addAsyncCleanup(self.store.close)
        self.manager = SessionManager()
        self.addAsyncCleanup(self.manager.shutdown)
        projects = ProjectService(self.project.parent, registry=ProjectRegistry(self.root / "projects.json"))
        self.sender = AsyncMock(return_value=None)
        self.plugin = SimpleNamespace(
            settings=self.config, project_service=projects, store=self.store,
            application=VoteApplication(self.config, projects, self.store, self.manager,
                                        VoteRouter(), sender=self.sender),
        )
        self.plugin.preheat = PreheatService(self.plugin)
        self.command = PreheatCommand(self.plugin)

    async def ready(self):
        reply = await self.command.run("alias")
        self.assertIn("已就绪", reply)
        self.assertEqual(await self.store.work_project_path("w1"), str(self.project))

    async def start(self, group="g1", project="demo"):
        return await self.command.start(group, "umo-" + group, project)

    async def assert_local(self, group="g1"):
        session, note = await self.start(group)
        self.assertEqual(note, "")
        stored = await self.store.get_session(session.id)
        self.assertFalse(stored.preheat_frozen)
        self.assertIsNone(stored.external_work_id)

    async def assert_frozen(self, result):
        session, note = result
        self.assertIn("已匹配 1 人", note)
        stored = await self.store.get_session(session.id)
        self.assertTrue(stored.preheat_frozen)
        self.assertEqual(stored.external_work_id, "w1")

    async def assert_invalidated(self):
        with self.assertRaisesRegex(ValueError, "重新执行 /vote preheat"):
            await self.start()
        self.assertIsNone(await self.store.latest_session_for_group("g1"))
        self.sender.assert_not_awaited()
        await self.assert_local()
        await self.ready()
        await self.assert_frozen(await self.start("g2"))

    async def test_expiry_at_thirty_minutes_blocks_once_then_allows_recovery(self):
        # Patch only the service clock so asyncio deadlines remain real.
        with patch("src.preheat_service.time") as clock:
            clock.monotonic.return_value = 10
            await self.ready()
            clock.monotonic.return_value += 1800
            await self.assert_invalidated()

    async def test_file_changed_after_confirmation(self):
        await self.ready()
        self.image.write_bytes(b"replacement with a different size")
        await self.assert_invalidated()

    async def test_removing_last_image_invalidates_on_first_attempt(self):
        await self.ready()
        self.image.unlink()
        with self.assertRaisesRegex(ValueError, "重新执行 /vote preheat"):
            await self.start()
        self.sender.assert_not_awaited()
        self.image.write_bytes(b"new image")
        await self.assert_local()

    async def test_config_changed_after_confirmation(self):
        await self.ready()
        settings = replace(self.config, recursive_scan=not self.config.recursive_scan)
        self.plugin.settings = self.plugin.application.config = settings
        await self.assert_invalidated()

    async def test_change_between_preview_and_confirm_cannot_write_catalogue(self):
        service = self.plugin.preheat
        preview = await service.preview({"project": "demo"})
        (self.project / "extra.png").write_bytes(b"extra")
        with self.assertRaisesRegex(ValueError, "项目已变化"):
            await service.confirm({"preview_id": preview["preview_id"]})
        self.assertIsNone(await self.store.work_project_path("w1"))
        await self.ready()

    async def test_restart_keeps_catalogue_but_loses_pending_handoff(self):
        await self.ready()
        await self.manager.shutdown()
        await self.store.close()
        await self.boot()
        self.assertEqual(await self.store.work_project_path("w1"), str(self.project))
        await self.assert_local()
        await self.ready()
        await self.assert_frozen(await self.start("g2"))

    async def test_concurrent_alias_blocked_until_first_group_consumes(self):
        await self.ready()
        entered, release = asyncio.Event(), asyncio.Event()
        create = self.store.create_session

        async def delayed_create(session, candidates, bindings):
            if session.group_id == "g1":
                entered.set()
                await release.wait()
            await create(session, candidates, bindings)

        with patch.object(self.store, "create_session", delayed_create):
            first = asyncio.create_task(self.start())
            try:
                await asyncio.wait_for(entered.wait(), timeout=3)
                with self.assertRaisesRegex(ValueError, "正在使用预热"):
                    await self.start("g2", "alias")
                self.assertIsNone(await self.store.latest_session_for_group("g2"))
            finally:
                release.set()
                result = await first
        await self.assert_frozen(result)
        await self.assert_local("g2")

    async def test_cancel_after_commit_consumes_handoff_and_excludes_recovery(self):
        await self.ready()
        committed, release = threading.Event(), threading.Event()
        create = self.store._create_session_sync

        def delayed_commit(*args):
            create(*args)
            committed.set()
            if not release.wait(3):
                raise TimeoutError("commit barrier")

        with patch.object(self.store, "_create_session_sync", delayed_commit):
            start = asyncio.create_task(self.start())
            try:
                self.assertTrue(await asyncio.to_thread(committed.wait, 2))
                start.cancel()
                await asyncio.sleep(0)
            finally:
                release.set()
                with self.assertRaises(asyncio.CancelledError):
                    await start
        self.assertEqual(await self.store.list_incomplete_sessions(), [])
        self.assertEqual((await self.store.latest_session_for_group("g1")).status, SessionStatus.CANCELLED)
        self.sender.assert_not_awaited()
        await self.assert_local("g2")

    async def test_repeated_cancel_during_start_cleanup_cannot_reuse_handoff(self):
        await self.ready()
        reading, saving, release = asyncio.Event(), asyncio.Event(), asyncio.Event()
        save = self.store.save_session

        async def delayed_read(session_id):
            reading.set()
            await asyncio.Event().wait()

        async def delayed_save(session):
            saving.set()
            await release.wait()
            await save(session)

        with patch.object(self.store, "list_candidates", delayed_read), patch.object(
            self.store, "save_session", delayed_save
        ):
            task = asyncio.create_task(self.start())
            await asyncio.wait_for(reading.wait(), 2)
            task.cancel()
            await asyncio.wait_for(saving.wait(), 2)
            task.cancel()
            release.set()
            with self.assertRaises(asyncio.CancelledError):
                await asyncio.wait_for(task, 2)
        self.assertEqual(await self.store.list_incomplete_sessions(), [])
        await self.assert_local("g2")

    async def test_shutdown_during_stop_keeps_session_cancelled(self):
        entered, closing, release = asyncio.Event(), asyncio.Event(), asyncio.Event()
        close_windows = self.store.close_vote_windows

        async def blocked_sender(*args):
            entered.set()
            await asyncio.Event().wait()

        async def delayed_close(*args):
            closing.set()
            await release.wait()
            await close_windows(*args)

        self.sender.side_effect = blocked_sender
        session, _ = await self.start()
        await asyncio.wait_for(entered.wait(), 2)
        with patch.object(self.store, "close_vote_windows", delayed_close):
            stop = asyncio.create_task(self.plugin.application.stop("g1", umo="umo-g1"))
            await asyncio.wait_for(closing.wait(), 2)
            shutdown = asyncio.create_task(self.manager.shutdown())
            await asyncio.sleep(0)
            release.set()
            await asyncio.wait_for(asyncio.gather(stop, shutdown), 2)
        self.assertEqual((await self.store.get_session(session.id)).status, SessionStatus.CANCELLED)
        self.assertEqual(await self.store.list_incomplete_sessions(), [])

    async def test_failed_start_releases_claim_but_preserves_preheat_for_retry(self):
        await self.ready()
        with patch.object(self.store, "create_session", side_effect=OSError("disk full")):
            with self.assertRaisesRegex(OSError, "disk full"):
                await self.start()
        self.assertIsNone(await self.store.latest_session_for_group("g1"))
        self.sender.assert_not_awaited()
        await self.assert_frozen(await self.start("g2", "alias"))
        await self.assert_local()
        self.connector.match.assert_awaited_once()

    async def test_empty_project_and_connector_failure_leave_no_pending_result(self):
        self.image.unlink()
        self.assertIn("没有可用图片", await self.command.run("demo"))
        self.connector.match.assert_not_awaited()
        self.image.write_bytes(b"fixture")
        self.connector.match.side_effect = TimeoutError("synthetic failure")
        self.assertIn("预热失败", await self.command.run("demo"))
        self.assertIsNone(await self.store.work_project_path("w1"))
        await self.assert_local()
        self.connector.match.side_effect = None
        await self.ready()
        await self.assert_frozen(await self.start("g2"))
