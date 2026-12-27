from __future__ import annotations

import asyncio
from dataclasses import dataclass
from typing import Awaitable, Callable, Dict, Optional

from .logging_utils import get_logger
from .models import Session, SessionStatus

logger = get_logger()


class SessionAlreadyActiveError(RuntimeError):
    pass


class SessionNotFoundError(KeyError):
    pass


def same_origin(session: Session, umo: str) -> bool:
    return not session.umo or session.umo == umo


def require_origin(session: Session, umo: str) -> None:
    if not same_origin(session, umo):
        raise SessionNotFoundError(session.group_id)


class SessionControl:
    def __init__(self):
        self._resume_event = asyncio.Event()
        self._resume_event.set()
        self._stop_event = asyncio.Event()
        self._finish_event = asyncio.Event()
        self._wake_event = asyncio.Event()
        self.seconds_until_next: Optional[float] = None
        self._interval_deadline: Optional[float] = None

    def remaining_seconds(self) -> Optional[float]:
        if self._interval_deadline is not None and self._resume_event.is_set():
            return max(0.0, self._interval_deadline - asyncio.get_running_loop().time())
        return self.seconds_until_next

    async def wait_if_paused(self) -> None:
        await self._resume_event.wait()

    def pause(self) -> None:
        self.seconds_until_next = self.remaining_seconds()
        self._interval_deadline = None
        self._resume_event.clear()
        self._wake_event.set()

    def resume(self) -> None:
        self._resume_event.set()
        self._wake_event.set()

    def request_stop(self) -> None:
        self._stop_event.set()
        self._resume_event.set()
        self._wake_event.set()

    def request_finish(self) -> None:
        self._finish_event.set()
        self._resume_event.set()
        self._wake_event.set()

    async def wait_for_interval(self, seconds: int) -> None:
        loop = asyncio.get_event_loop()
        remaining = float(max(0, seconds))
        self.seconds_until_next = remaining
        try:
            while remaining > 0:
                if self.stop_requested or self.finish_requested:
                    return
                self._wake_event.clear()
                await self.wait_if_paused()
                if self.stop_requested or self.finish_requested:
                    return
                started_at = loop.time()
                self._interval_deadline = started_at + remaining
                try:
                    await asyncio.wait_for(self._wake_event.wait(), timeout=remaining)
                except asyncio.TimeoutError:
                    return
                remaining -= max(0.0, loop.time() - started_at)
                self._interval_deadline = None
                self.seconds_until_next = max(0.0, remaining)
        finally:
            self.seconds_until_next = None
            self._interval_deadline = None

    @property
    def stop_requested(self) -> bool:
        return self._stop_event.is_set()

    @property
    def finish_requested(self) -> bool:
        return self._finish_event.is_set()


@dataclass
class ManagedSession:
    session: Session
    control: SessionControl
    task: asyncio.Task


Runner = Callable[[Session, SessionControl], Awaitable[None]]


class SessionManager:
    """Owns one cancellable asyncio task per group and prevents orphan tasks."""

    def __init__(self):
        self._sessions: Dict[str, ManagedSession] = {}
        self._lock = asyncio.Lock()

    async def start(self, session: Session, runner: Runner) -> None:
        async with self._lock:
            if session.group_id in self._sessions:
                raise SessionAlreadyActiveError("group already has an active vote session")
            control = SessionControl()
            task = asyncio.create_task(self._run(session, control, runner), name="image-vote-%s" % session.id)
            self._sessions[session.group_id] = ManagedSession(session, control, task)

    async def _run(self, session: Session, control: SessionControl, runner: Runner) -> None:
        try:
            await runner(session, control)
        except asyncio.CancelledError:
            # 取消后的落库状态由应用层决定：显式 stop 才是 CANCELLED，插件卸载/重载要留下可恢复的会话。
            raise
        except Exception as exc:
            session.status = SessionStatus.FAILED
            session.error_message = str(exc)
        finally:
            async with self._lock:
                current = self._sessions.get(session.group_id)
                if current is not None and current.session.id == session.id:
                    self._sessions.pop(session.group_id, None)

    async def _get(self, group_id: str, umo: str = "") -> ManagedSession:
        async with self._lock:
            managed = self._sessions.get(group_id)
        if managed is None:
            raise SessionNotFoundError(group_id)
        require_origin(managed.session, umo)
        return managed

    async def pause(self, group_id: str, umo: str = "") -> ManagedSession:
        managed = await self._get(group_id, umo)
        managed.control.pause()
        managed.session.status = SessionStatus.PAUSED
        return managed

    async def resume(self, group_id: str, umo: str = "") -> ManagedSession:
        managed = await self._get(group_id, umo)
        managed.control.resume()
        managed.session.status = SessionStatus.RUNNING
        return managed

    async def finish(self, group_id: str, umo: str = "") -> ManagedSession:
        managed = await self._get(group_id, umo)
        managed.control.request_finish()
        return managed

    async def stop(self, group_id: str, umo: str = "") -> Session:
        managed = await self._get(group_id, umo)
        managed.control.request_stop()
        managed.task.cancel()
        await asyncio.gather(managed.task, return_exceptions=True)
        return managed.session

    async def active_for_group(self, group_id: str) -> Optional[ManagedSession]:
        async with self._lock:
            return self._sessions.get(group_id)

    async def shutdown(self) -> None:
        async with self._lock:
            sessions = list(self._sessions.values())
        for managed in sessions:
            managed.task.cancel()
        if sessions:
            await asyncio.gather(*(managed.task for managed in sessions), return_exceptions=True)
