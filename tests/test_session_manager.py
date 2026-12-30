import asyncio
import unittest

from src.models import Session, SessionStatus
from src.session_manager import SessionManager


class SessionManagerTest(unittest.TestCase):
    def test_immediate_shutdown_and_stop_release_group_before_first_runner_step(self):
        async def scenario():
            manager = SessionManager()
            for action in ("stop", "shutdown"):
                session = Session(action, "AAAA", "g1", "umo", "demo", "")
                await manager.start(session, lambda *_: asyncio.Event().wait())
                if action == "shutdown":
                    await manager.shutdown()
                else:
                    await manager.stop("g1", umo="umo")
                self.assertIsNone(await manager.active_for_group("g1"))

        asyncio.run(scenario())

    def test_shutdown_cancels_runner_and_releases_group(self):
        async def scenario():
            manager = SessionManager()
            started = asyncio.Event()

            async def runner(session, control):
                started.set()
                await asyncio.Event().wait()

            session = Session("s1", "A7F3", "g1", "umo", "project", "/tmp/project", SessionStatus.PREPARING)
            await manager.start(session, runner)
            await asyncio.wait_for(started.wait(), timeout=1)
            self.assertIsNotNone(await manager.active_for_group("g1"))
            await manager.shutdown()
            self.assertIsNone(await manager.active_for_group("g1"))

        asyncio.run(scenario())

