from __future__ import annotations

import asyncio
import json
import os
import secrets
import uuid
import zipfile
from collections import Counter
from dataclasses import dataclass, replace
from datetime import datetime, timezone
from pathlib import Path
from typing import Awaitable, Callable, Optional, Sequence, Union

from .config import VoteConfig
from .character_service import assign_characters, character_key, character_layout, character_of, select_character_images
from .ai_summary_service import AiSummaryService, build_summary_statistics
from .logging_utils import get_logger
from .maintenance import owned_temporary_directory
from .models import (
    Candidate, ImageSelectionSnapshot, MessageStamp, SendContext, SendReceipt, SendStatus,
    Session, SessionStatus, Vote, VoteDecision, VoteSource, VoteWindow,
)
from .path_guard import PathGuard
from .persistence import CommittedStartCancelled, SQLiteStore
from .project_service import ProjectService
from .project_scanner import source_key
from .reply_resolver import ReplyPayload
from .session_manager import SessionAlreadyActiveError, SessionManager, SessionManagerClosed, SessionNotFoundError, require_origin, same_origin
from .report_generator import CleanupResult, PLUGIN_NAME, REPORT_MARKER, ReportCleanupService
from .report_activity import ReportActivity
from .statistics_service import calculate_statistics
from .vote_collector import VoteRouter
from .vote_timing import VoteActivity, after_image, resolve_window


def utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()


@dataclass
class PurgeResult:
    """彻底删除的结果：报告目录数、票数、候选数。"""

    session_id: str
    short_id: str
    reports: int = 0
    votes: int = 0
    candidates: int = 0


logger = get_logger()


class VoteApplication:
    """Framework-neutral application service for command handlers and event listeners."""

    def __init__(
        self,
        config: VoteConfig,
        projects: ProjectService,
        store: SQLiteStore,
        sessions: SessionManager,
        router: VoteRouter,
        sender: Optional[Callable[
            [Session, Candidate, Sequence[Path]], Awaitable[Optional[Union[str, SendReceipt]]]
        ]] = None,
        report_generator: Optional[object] = None,
        image_processor: Optional[object] = None,
        ai_summary_service: Optional[AiSummaryService] = None,
        notifier: Optional[Callable[[str, str], Awaitable[None]]] = None,
        file_sender: Optional[Callable[[str, Path, str], Awaitable[None]]] = None,
        report_activity: Optional[ReportActivity] = None,
    ):
        self.config = config
        self.projects = projects
        self.store = store
        self.sessions = sessions
        self.router = router
        self.sender = sender
        self.report_generator = report_generator
        self.image_processor = image_processor
        self.ai_summary_service = ai_summary_service
        self.notifier = notifier
        self.file_sender = file_sender
        # 报告读取、生成与清理的互斥由应用层持有，网页工作区与群命令共用同一份状态。
        self.report_activity = report_activity or ReportActivity()
        self._range_warned: set = set()
        self.vote_activity = VoteActivity()

    async def prepare_session(self, group_id: str, umo: str, project_name: str, preheat=None,
                              gender_filter="all", interval_seconds=None) -> Session:
        if self.config.allowed_group_ids and group_id not in self.config.allowed_group_ids:
            raise PermissionError("group is not allowed to use image voting")
        if await self.sessions.active_for_group(group_id) is not None:
            raise SessionAlreadyActiveError("group already has an active vote session")
        options = self.projects.resolve_options(project_name)
        recursive = bool(options.get("recursive", self.config.recursive_scan))
        snapshot = self.projects.inspect(project_name, recursive)
        if preheat is not None:
            preheat.validate(snapshot)
        if not snapshot.candidates:
            raise ValueError("project contains no supported images")
        assigned = assign_characters(snapshot.candidates)
        bindings = {item.session_character_id: preheat.bindings[source_key(original)]
                    for original, item in zip(snapshot.candidates, assigned)} if preheat else {}
        if gender_filter != "all":
            assigned = tuple(item for item in assigned
                             if bindings[item.session_character_id].get("gender") == gender_filter)
            if not assigned:
                raise ValueError("筛选后没有可用角色")
        selected = select_character_images(
            assigned, self.config.max_images_per_character, self.config.random_select_character_images,
        )
        output_root = Path(self.config.output_root).expanduser()
        output_root.mkdir(parents=True, exist_ok=True)
        if not output_root.is_dir() or not os.access(str(output_root), os.W_OK):
            raise PermissionError("output directory is not writable")
        session_id = uuid.uuid4().hex
        interval_seconds = int(interval_seconds or options.get("interval_seconds") or self.config.default_interval_seconds)
        session = Session(
            id=session_id,
            short_id=secrets.token_hex(4).upper(),
            group_id=group_id,
            umo=umo,
            project_name=project_name.strip() or snapshot.project_name,
            project_path=snapshot.project_path,
            status=SessionStatus.PREPARING,
            interval_seconds=interval_seconds,
            final_grace_seconds=max(self.config.effective_final_grace_seconds, interval_seconds),
            score_min=self.config.score_min,
            score_max=self.config.score_max,
            candidate_count=len(selected),
            preheat_frozen=preheat is not None,
            work_id=preheat.work_id if preheat else None,
            external_work_id=preheat.external_work_id if preheat else None,
            character_count=len({character_key(item) for item in selected}),
            created_at=utc_now(),
            time_routing=True,
            vote_policy=self.config.same_user_vote_policy,
            image_selection=ImageSelectionSnapshot(
                original_count=len(assigned),
                character_counts=dict(Counter(character_key(item) for item in assigned)),
                maximum=self.config.max_images_per_character,
                random_select=self.config.random_select_character_images,
                show_details=self.config.show_image_selection_details,
            ),
        )
        candidates = tuple(replace(item, id=f"{session.id}:{item.id}", session_id=session.id) for item in selected)
        await self.store.create_session(session, candidates, bindings)
        for warning in snapshot.warnings:
            logger.warning("项目 %s：%s", snapshot.project_name, warning)
        logger.info(
            "创建 session %s（群 %s，项目 %s，图片 %d 张，排序 %s）",
            session.short_id,
            group_id,
            session.project_name,
            len(candidates),
            snapshot.sort_mode,
        )
        return session

    async def start_session(self, group_id: str, umo: str, project_name: str, preheat=None,
                              gender_filter="all", interval_seconds=None) -> Session:
        with self.sessions.operation():
            if self.sender is None:
                raise RuntimeError("a platform sender is required to start a session")
            session = await self.prepare_session(group_id, umo, project_name, preheat, gender_filter, interval_seconds)
            try:
                await self._start_existing_session(session)
            except (SessionAlreadyActiveError, SessionManagerClosed, asyncio.CancelledError) as exc:
                session.status = SessionStatus.CANCELLED
                session.error_message = str(exc) or "session start cancelled"
                session.finished_at = utc_now()
                # A second cancellation must not interrupt the compensating write,
                # including time spent waiting for SQLite's lock.
                cleanup = asyncio.create_task(self.store.save_session(session))
                cancelled = isinstance(exc, asyncio.CancelledError)
                while not cleanup.done():
                    try:
                        await asyncio.shield(cleanup)
                    except asyncio.CancelledError:
                        cancelled = True
                cleanup.result()
                if cancelled:
                    raise CommittedStartCancelled() from exc
                raise
            return session

    async def _start_existing_session(self, session: Session, finish_immediately: bool = False) -> None:
        candidates = await self.store.list_candidates(session.id)

        async def runner(current_session: Session, control) -> None:
            if finish_immediately:
                control.request_finish()
            await self.run_session(current_session, candidates, control)

        await self.sessions.start(session, runner)

    async def run_session(self, session: Session, candidates: Sequence[Candidate], control) -> None:
        await self._heal_project_name(session)
        session.status = SessionStatus.RUNNING
        session.started_at = session.started_at or utc_now()
        session.finished_at = None
        self.vote_activity.reopen(session.group_id, session.id)
        await self.store.save_session(session)
        logger.info(
            "session %s 开始轮播：从第 %d 张继续，共 %d 张，间隔 %d 秒",
            session.short_id,
            session.current_index + 1,
            len(candidates),
            session.interval_seconds,
        )
        try:
            consecutive_failures = 0
            merge_character_images = bool(getattr(self.config, "merge_character_images", False))
            merge_limit = int(getattr(self.config, "merge_character_images_max", 0) or 0)
            layout = character_layout(candidates)
            sent_through = session.current_index
            for index in range(session.current_index, len(candidates)):
                if index < sent_through:
                    continue
                await control.wait_if_paused()
                if control.stop_requested:
                    await self._cancel_session(session)
                    return
                if control.finish_requested:
                    logger.info("session %s 收到 finish，停止后续图片发送", session.short_id)
                    break
                candidate = candidates[index]
                candidate_character = character_of(candidate)
                if not self.config.external_connector_include_character_bio or not session.preheat_frozen:
                    candidate.character_bio = None
                previous_character = character_key(candidates[index - 1]) if index > 0 else None
                if character_key(candidate) != previous_character:
                    # 上个人物的窗口已结束；下一人物首张成功前不接收普通数字票。
                    if session.time_routing:
                        await self.store.close_vote_windows(session.id, utc_now())
                    session.active_candidate_id = None
                    session.active_character = None
                    await self.store.save_session(session)
                group = (
                    self._character_image_group(candidates, index)
                    if merge_character_images
                    else [candidate]
                )
                if merge_character_images and merge_limit > 0:
                    # 一条消息里的图片数有上限：帧太大时 NapCat/QQ 会直接断开连接。
                    group = group[:merge_limit]
                candidate.send_context = self._send_context(
                    layout, index, len(group), merge_character_images, merge_limit
                )
                paths = [
                    PathGuard(Path(session.project_path)).ensure_within(
                        Path(session.project_path) / member.source_relative_path, allow_root=False
                    )
                    for member in group
                ]
                started_at = asyncio.get_event_loop().time()
                self.vote_activity.start_send(session.group_id)
                try:
                    timeout = float(getattr(self.config, "send_timeout_seconds", 0) or 0)
                    if timeout > 0:
                        receipt = await asyncio.wait_for(
                            self.sender(session, candidate, paths), timeout=timeout
                        )
                    else:
                        receipt = await self.sender(session, candidate, paths)
                    acknowledged_at = receipt.received_at if isinstance(receipt, SendReceipt) else utc_now()
                    for member in group:
                        member.send_status = SendStatus.SENT
                        member.sent_at = acknowledged_at
                        if isinstance(receipt, SendReceipt):
                            member.message_id = receipt.message_id
                            member.message_time = receipt.message_time
                            member.message_sequence = receipt.sequence
                    session.active_candidate_id = candidate.id
                    session.active_character = candidate_character
                    consecutive_failures = 0
                    logger.debug(
                        "session %s 已发送第 %d-%d/%d 张（%s）：%s",
                        session.short_id,
                        candidate.display_index,
                        group[-1].display_index,
                        len(candidates),
                        candidate_character,
                        "、".join(member.source_relative_path for member in group),
                    )
                except Exception as exc:
                    detail = (
                        "发送超时（超过 %s 秒未返回）" % timeout
                        if isinstance(exc, asyncio.TimeoutError)
                        else str(exc)
                    )
                    for member in group:
                        member.send_status = SendStatus.SEND_FAILED
                    session.error_message = detail
                    consecutive_failures += 1
                    logger.warning(
                        "session %s 第 %d-%d 张这一条发送失败（连续第 %d 条）；本人物已有成功图片时仍继续接收人物票：%s",
                        session.short_id,
                        candidate.display_index,
                        group[-1].display_index,
                        consecutive_failures,
                        detail,
                    )
                elapsed = asyncio.get_event_loop().time() - started_at
                logger.debug(
                    "session %s 第 %d-%d 张发送耗时 %.1f 秒",
                    session.short_id,
                    candidate.display_index,
                    group[-1].display_index,
                    elapsed,
                )
                session.current_index = index + len(group)
                sent_through = session.current_index
                is_last = session.current_index >= len(candidates)
                next_is_same_character = (
                    not merge_character_images
                    and not is_last
                    and character_key(candidates[session.current_index]) == character_key(candidate)
                )
                if session.interval_seconds > 0 and not next_is_same_character and not is_last:
                    self._log_send_pace(session, candidate, group, elapsed)
                window = (
                    VoteWindow(session.id, candidate.id, candidate.sent_at)
                    if session.time_routing and candidate.send_status == SendStatus.SENT else None
                )
                await self.store.save_send_progress(session, group, window)
                self.vote_activity.finish_send(session.group_id, session.id)
                limit = self.config.send_failure_pause_threshold
                if limit and consecutive_failures >= limit:
                    await self._pause_after_send_failures(session, consecutive_failures)
                    return
                if control.stop_requested:
                    await self._cancel_session(session)
                    return
                if control.finish_requested:
                    break
                # 同一人物的图片连续发送；最后一张成功发送后才开始完整人物投票间隔。
                if not next_is_same_character:
                    await control.wait_for_interval(self._next_wait_seconds(session, is_last))

            session.status = SessionStatus.FINALIZING
            session.finished_at = utc_now()
            if session.time_routing:
                await self.store.close_vote_windows(session.id, session.finished_at)
            await self.store.save_session(session)
            logger.info("session %s 进入 FINALIZING，已发送 %d 张", session.short_id, session.current_index)
            if self.config.notify_on_finish:
                await self._notify_cutoff(session)
            await self.vote_activity.seal(session)
            votes = await self.store.list_votes(session.id)
            statistics = calculate_statistics(
                candidates,
                votes,
                score_min=session.score_min,
                score_max=session.score_max,
            )
            if self.ai_summary_service is not None and self.config.ai_summary_enabled:
                summary = await self.ai_summary_service.summarize(
                    build_summary_statistics(
                        session.project_name,
                        statistics,
                        top_n=self.config.ai_top_n,
                        bottom_n=self.config.ai_bottom_n,
                        score_min=session.score_min,
                        score_max=session.score_max,
                    ),
                    umo=session.umo,
                )
                if summary:
                    session.ai_summary = summary
                    logger.info("session %s AI 总结完成（%d 字）", session.short_id, len(summary))
                else:
                    logger.warning("session %s AI 总结为空，继续按纯统计生成报告", session.short_id)
            session.status = SessionStatus.COMPLETED
            await self.store.save_session(session)
            report_enabled = (
                self.config.auto_report_on_finish
                and self.report_generator is not None
                and self.image_processor is not None
            )
            if self.config.notify_on_finish:
                await self._notify_finish(session, statistics, report_enabled)
            if report_enabled:
                logger.info("session %s 生成报告：模式=%s", session.short_id, self.config.report_mode)
                try:
                    report_path = await self._generate_report(session, candidates, statistics)
                    session.output_path = str(report_path)
                    if session.error_message and session.error_message.startswith('report generation failed:'):
                        session.error_message = None
                    await self.store.save_session(session)
                    logger.info("session %s 报告已生成：%s", session.short_id, report_path)
                    if self.config.send_report_html and self.config.report_mode == "single_html":
                        await self._send_report_file(session, report_path)
                    if self.config.notify_on_finish:
                        await self._notify(
                            session.umo,
                            "报告已生成：%s/%s" % (report_path.parent.name, report_path.name),
                        )
                except Exception as exc:
                    session.error_message = "report generation failed: %s" % exc
                    await self.store.save_session(session)
                    logger.error("session %s 报告生成失败，可用 /vote export 重试：%s", session.short_id, exc)
                    if self.config.notify_on_finish:
                        await self._notify(session.umo, "报告生成失败，可由管理员执行 /vote export 重试。")
        except asyncio.CancelledError:
            if control.stop_requested:
                await self._cancel_session(session)
                logger.info("session %s 已按 /vote stop 取消", session.short_id)
            else:
                await self._pause_for_recovery(session)
            raise
        except Exception as exc:
            session.status = SessionStatus.FAILED
            session.error_message = str(exc)
            session.finished_at = utc_now()
            await self.store.save_session(session)
            logger.error("session %s 运行失败：%s", session.short_id, exc)
            raise
        finally:
            self.vote_activity.finish_send(session.group_id, session.id)

    async def _cancel_session(self, session: Session) -> None:
        session.status = SessionStatus.CANCELLED
        session.finished_at = utc_now()
        self.vote_activity.finish_send(session.group_id, session.id)
        if session.time_routing:
            await self.store.close_vote_windows(session.id, session.finished_at)
        await self.vote_activity.seal(session)
        await self.store.save_session(session)

    async def _pause_for_recovery(self, session: Session) -> None:
        """插件卸载/重载导致的停止：留下可恢复的暂停态，等管理员 /vote resume。"""
        session.status = SessionStatus.PAUSED
        session.error_message = "插件卸载或重载导致轮播中断，已暂停；执行 /vote resume 可继续。"
        await self.store.save_session(session)
        logger.info(
            "session %s 因插件卸载/重载暂停在第 %d 张，可用 /vote resume 继续",
            session.short_id,
            session.current_index,
        )

    async def _pause_after_send_failures(self, session: Session, failures: int) -> None:
        session.status = SessionStatus.PAUSED
        session.error_message = "连续 %d 条消息发送失败，已自动暂停" % failures
        await self.store.save_session(session)
        logger.error("session %s 连续 %d 条消息发送失败，已自动暂停", session.short_id, failures)
        await self._notify(
            session.umo,
            "投票已自动暂停：连续 %d 条消息发送失败（一条消息可能含多张图）。\n"
            "请检查机器人状态，由管理员执行 /vote resume 继续。" % failures,
        )

    async def _notify(self, umo: str, text: str) -> None:
        if self.notifier is None:
            return
        try:
            await self.notifier(umo, text)
        except Exception as exc:
            logger.warning("通知发送失败：%s", exc)

    async def _notify_cutoff(self, session: Session) -> None:
        """截止符号：这条消息之后发送的数字与引用票都不再计入。"""
        await self._notify(
            session.umo,
            "⏹ 投票截止：%s\n已发送 %d/%d 张。此刻起发送的数字与引用票不再计入，正在结算…"
            % (session.project_name, session.current_index, session.candidate_count),
        )

    async def _notify_finish(self, session: Session, statistics, report_enabled: bool) -> None:
        hint = "报告生成中，完成后会再提示一次。" if report_enabled else "报告未生成，需要时执行 /vote export。"
        await self._notify(
            session.umo,
            "📊 结算完成：%s\n有效票：%d，参与人数：%d\n%s"
            % (
                session.project_name,
                statistics.total_valid_votes,
                statistics.unique_voters,
                hint,
            ),
        )

    async def _send_report_file(self, session: Session, report_dir: Path) -> None:
        """把单文件报告作为附件发到投票群。"""
        if self.file_sender is None:
            return
        html = Path(report_dir) / "index.html"
        if not html.is_file():
            return
        try:
            await self.file_sender(session.umo, html, "%s-报告.html" % session.project_name)
            logger.info("session %s 单文件报告已发到群里", session.short_id)
        except Exception as exc:
            logger.warning("单文件报告发送失败，可到报告目录自行取用：%s", exc)

    async def recover_incomplete_sessions(self) -> None:
        for session in await self.store.list_incomplete_sessions():
            session.status = SessionStatus.PAUSED
            session.error_message = "插件重启后暂停，未自动继续；执行 /vote resume 可继续。"
            await self.store.save_session(session)
            logger.info(
                "恢复未完成 session %s（群 %s）为 PAUSED，进度 %d/%d",
                session.short_id,
                session.group_id,
                session.current_index,
                session.candidate_count,
            )
            if self.config.auto_resume_after_restart and self.sender is not None:
                try:
                    await self._start_existing_session(session)
                    logger.info("session %s 已按 auto_resume_after_restart 自动继续", session.short_id)
                except Exception as exc:
                    logger.error("session %s 自动恢复失败：%s", session.short_id, exc)

    async def resume_recovered_session(self, group_id: str, umo: str = "") -> Session:
        if self.sender is None:
            raise RuntimeError("a platform sender is required to resume a session")
        session = await self.store.latest_session_for_group(group_id)
        if session is None or session.status != SessionStatus.PAUSED:
            raise RuntimeError("no recoverable paused session for this group")
        require_origin(session, umo)
        await self._start_existing_session(session)
        return session

    async def pause(self, group_id: str, umo: str = "") -> Session:
        managed = await self.sessions.pause(group_id, umo)
        await self.store.save_session(managed.session)
        logger.info("session %s 已暂停", managed.session.short_id)
        return managed.session

    async def resume(self, group_id: str, umo: str = "") -> Session:
        managed = await self.sessions.active_for_group(group_id)
        if managed is None:
            return await self.resume_recovered_session(group_id, umo)
        managed = await self.sessions.resume(group_id, umo)
        await self.store.save_session(managed.session)
        logger.info("session %s 已继续", managed.session.short_id)
        return managed.session

    async def finish(self, group_id: str, umo: str = "") -> Session:
        managed = await self.sessions.active_for_group(group_id)
        if managed is None:
            session = await self.store.latest_session_for_group(group_id)
            if session is None or session.status != SessionStatus.PAUSED:
                raise SessionNotFoundError(group_id)
            require_origin(session, umo)
            await self._start_existing_session(session, finish_immediately=True)
            return session
        managed = await self.sessions.finish(group_id, umo)
        await self.store.save_session(managed.session)
        logger.info("session %s 收到 finish 请求", managed.session.short_id)
        return managed.session

    async def stop(self, group_id: str, umo: str = "") -> Session:
        managed = await self.sessions.active_for_group(group_id)
        if managed is None:
            session = await self.store.latest_session_for_group(group_id)
            if session is None or session.status != SessionStatus.PAUSED:
                raise SessionNotFoundError(group_id)
            require_origin(session, umo)
            await self._cancel_session(session)
            return session
        session = await self.sessions.stop(group_id, umo)
        if session.status != SessionStatus.CANCELLED:
            await self._cancel_session(session)
        logger.info("session %s 已停止并保留已收投票（进度 %d/%d）", session.short_id, session.current_index, session.candidate_count)
        return session

    async def export_latest(self, group_id: str, regenerate_ai: bool = False) -> Path:
        if self.report_generator is None or self.image_processor is None:
            raise RuntimeError("report generation is not configured")
        session = await self.store.latest_session_for_group(group_id)
        if session is None or session.status not in {SessionStatus.COMPLETED, SessionStatus.CANCELLED}:
            raise RuntimeError("no completed or cancelled session can be exported")
        self.report_activity.reserve_export(session.id)
        try:
            return await self.export_session(session.id, regenerate_ai=regenerate_ai)
        finally:
            self.report_activity.release_export(session.id)

    async def send_report(self, group_id: str, selector: str = "") -> Session:
        """重新发送本群最近一场或指定场次已经生成的报告。"""
        if self.file_sender is None:
            raise RuntimeError("当前平台不支持发送报告文件")
        selector = selector.strip()
        if selector:
            page = await self.store.list_sessions(limit=200, group_id=group_id)
            matches = [
                item for item in page["sessions"]
                if item.id == selector or item.short_id.casefold() == selector.casefold()
            ]
            if not matches:
                raise FileNotFoundError("本群没有找到场次 %s" % selector)
            session = matches[0]
        else:
            session = await self.store.latest_session_for_group(group_id)
            if session is None:
                raise FileNotFoundError("本群还没有投票记录")
        if session.status not in {SessionStatus.COMPLETED, SessionStatus.CANCELLED}:
            raise ValueError("该场次尚未结束，不能发送报告")
        if not session.output_path:
            raise FileNotFoundError("该场次尚未生成报告，请先执行 /vote export")

        with self.report_activity.reading(session.id):
            report_dir = PathGuard(Path(self.config.output_root)).ensure_report_directory(
                Path(session.output_path), REPORT_MARKER, PLUGIN_NAME
            )
            marker = json.loads((report_dir / REPORT_MARKER).read_text(encoding="utf-8"))
            if marker.get("session_id") != session.id:
                raise PermissionError("报告与场次不匹配")
            data_path = PathGuard(report_dir).ensure_within(report_dir / "data.json", allow_root=False)
            if not data_path.is_file():
                raise FileNotFoundError("报告数据文件不存在，请重新生成报告")
            payload = json.loads(data_path.read_text(encoding="utf-8"))
            label = "%s-报告" % session.project_name
            if payload.get("report_mode") == "single_html":
                html = PathGuard(report_dir).ensure_within(report_dir / "index.html", allow_root=False)
                if not html.is_file():
                    raise FileNotFoundError("单文件报告不存在，请重新生成报告")
                await self.file_sender(session.umo, html, label + ".html")
            else:
                temporary = owned_temporary_directory(
                    Path(self.store.database_path).parent / "temp", "image-vote-send-"
                )
                try:
                    archive = Path(temporary.name) / "report.zip"

                    def pack():
                        guard = PathGuard(report_dir)
                        with zipfile.ZipFile(archive, "w", compression=zipfile.ZIP_DEFLATED) as output:
                            for file in report_dir.rglob("*"):
                                if file.is_file() and not file.is_symlink() and not file.name.startswith("."):
                                    safe = guard.ensure_within(file, allow_root=False)
                                    output.write(safe, str(file.relative_to(report_dir)))

                    await asyncio.to_thread(pack)
                    await self.file_sender(session.umo, archive, label + ".zip")
                finally:
                    temporary.cleanup()
        logger.info("session %s 报告已重新发送到群 %s", session.short_id, session.group_id)
        return session

    async def start_report_export(self, session_id: str, regenerate_ai: bool = False) -> None:
        """占位后把报告生成放到后台任务；生成期间拒绝重复生成、读取与清理。"""
        if self.report_generator is None or self.image_processor is None:
            raise RuntimeError('report generation is not configured')
        self.report_activity.reserve_export(session_id)
        try:
            session = await self.store.get_session(session_id)
            if session is None or session.status not in {SessionStatus.COMPLETED, SessionStatus.CANCELLED}:
                raise ValueError('只有已完成或已取消的场次可以导出')
            managed = await self.sessions.active_for_group(session.group_id)
            if managed and managed.session.id == session_id:
                raise ValueError('该场次尚在收尾，请稍后重试')
        except BaseException:
            self.report_activity.release_export(session_id)
            raise
        task = asyncio.create_task(self._run_report_export(session_id, regenerate_ai))
        self.report_activity.attach_task(session_id, task)

    async def _run_report_export(self, session_id: str, regenerate_ai: bool) -> None:
        try:
            await self.export_session(session_id, regenerate_ai=regenerate_ai)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            current = await self.store.get_session(session_id)
            if current is not None:
                current.error_message = 'report generation failed: ' + str(exc)
                await self.store.save_session(current)
        finally:
            self.report_activity.release_export(session_id)

    async def export_session(self, session_id: str, regenerate_ai: bool = False) -> Path:
        """报告的生成实现；入口调用前必须先用 report_activity 占位（见 export_latest / start_report_export）。"""
        if self.report_generator is None or self.image_processor is None:
            raise RuntimeError('report generation is not configured')
        session = await self.store.get_session(session_id)
        if session is None or session.status not in {SessionStatus.COMPLETED, SessionStatus.CANCELLED}:
            raise RuntimeError('only completed or cancelled sessions can be exported')
        await self._heal_project_name(session)
        candidates = await self.store.list_candidates(session.id)
        votes = await self.store.list_votes(session.id)
        statistics = calculate_statistics(
            candidates,
            votes,
            score_min=session.score_min,
            score_max=session.score_max,
        )
        if regenerate_ai:
            if self.ai_summary_service is None:
                raise RuntimeError('AI summary is disabled or unavailable')
            summary = await self.ai_summary_service.summarize(build_summary_statistics(
                session.project_name, statistics, top_n=self.config.ai_top_n,
                bottom_n=self.config.ai_bottom_n, score_min=session.score_min,
                score_max=session.score_max), umo=session.umo)
            if summary:
                session.ai_summary = summary
        report_path = await self._generate_report(session, candidates, statistics)
        session.output_path = str(report_path)
        if session.error_message and session.error_message.startswith('report generation failed:'):
            session.error_message = None
        await self.store.save_session(session)
        logger.info("session %s 重新导出报告：%s", session.short_id, report_path)
        return report_path

    def cleanup_reports(self, selector: str, confirmed: bool = False) -> CleanupResult:
        result = ReportCleanupService(Path(self.config.output_root)).cleanup(
            selector, confirmed=confirmed, activity=self.report_activity
        )
        logger.info("清理报告：selector=%s，删除 %d 个目录，跳过 %d 个使用中的报告",
                    selector, result.removed, result.skipped)
        return result

    def cleanup_expired_reports(self) -> CleanupResult:
        if not self.config.auto_cleanup_reports:
            return CleanupResult()
        result = ReportCleanupService(Path(self.config.output_root)).cleanup_expired(
            self.config.report_retention_days, activity=self.report_activity
        )
        logger.info("自动清理：删除 %d 个超过 %d 天的报告目录，跳过 %d 个使用中的报告",
                    result.removed, self.config.report_retention_days, result.skipped)
        return result

    async def purge_session(self, session_id: str, confirm: bool = False) -> PurgeResult:
        """彻底删除一场投票：报告目录 + 数据库里的票与候选，不可恢复。原图不受影响。"""
        if not confirm:
            raise ValueError('彻底删除需要确认')
        session = await self.store.get_session(session_id)
        if session is None:
            raise FileNotFoundError('场次不存在，可能已被删除')
        managed = await self.sessions.active_for_group(session.group_id)
        if managed is not None and managed.session.id == session.id:
            raise ValueError('该场次仍在运行或收尾，先结束再彻底删除')
        reports = 0
        if session.output_path:
            cleanup = ReportCleanupService(Path(self.config.output_root)).cleanup(
                session.id, activity=self.report_activity
            )
            reports = cleanup.removed
        deleted = await self.store.purge_session(session.id)
        logger.warning(
            "彻底删除场次 %s：报告 %d 个，票 %d 条，候选 %d 条",
            session.short_id,
            reports,
            deleted.get('votes', 0),
            deleted.get('candidates', 0),
        )
        return PurgeResult(
            session_id=session.id,
            short_id=session.short_id,
            reports=reports,
            votes=deleted.get('votes', 0),
            candidates=deleted.get('candidates', 0),
        )

    def _warn_range_mismatch(self, session: Session) -> None:
        """运行中改了评分范围时提醒一次：计票以会话快照为准，新范围下个会话生效。"""
        if session.id in self._range_warned:
            return
        if len(self._range_warned) > 200:
            # 长期运行的实例只保留最近的告警记录，避免这个集合无限增长。
            self._range_warned.clear()
        self._range_warned.add(session.id)
        logger.warning(
            "session %s 的评分范围是 %d-%d，当前配置是 %d-%d；本次投票按会话范围计票，新范围从下一个会话开始生效",
            session.short_id,
            session.score_min,
            session.score_max,
            self.config.score_min,
            self.config.score_max,
        )

    @staticmethod
    def _character_image_group(candidates: Sequence[Candidate], start: int) -> list:
        """合并发送时，把从 start 开始连续同人物的图片合成一组。"""
        character = character_key(candidates[start])
        group = [candidates[start]]
        index = start + 1
        while index < len(candidates) and character_key(candidates[index]) == character:
            group.append(candidates[index])
            index += 1
        return group

    @staticmethod
    def _send_context(layout, index: int, span: int, merged: bool, merge_limit: int):
        """把「第几位人物、第几张、这条含几张」整理成群消息文案用的上下文。"""
        character_ordinal, image_ordinal, image_count = layout[index]
        character_total = max(item[0] for item in layout)
        if merged and merge_limit > 0:
            group_total = max(1, -(-image_count // merge_limit))
            group_ordinal = (image_ordinal - 1) // merge_limit + 1
        else:
            group_total = image_count
            group_ordinal = image_ordinal
        return SendContext(
            character_ordinal=character_ordinal,
            character_total=character_total,
            image_ordinal=image_ordinal,
            image_span=span,
            image_count=image_count,
            group_ordinal=group_ordinal,
            group_total=group_total,
        )

    def _next_wait_seconds(self, session: Session, is_last: bool) -> int:
        """A character window always starts after its final image finishes sending."""
        if is_last:
            return session.final_grace_seconds
        return session.interval_seconds

    @staticmethod
    def _log_send_pace(session: Session, candidate: Candidate, group: Sequence[Candidate], elapsed: float) -> None:
        """发送耗时与人物间隔的关系：逐张按单张判定，合并按平均每张判定。

        合并发送一条消息里有多张图，整条耗时必然超过人物间隔，按整条 WARN 只会每个
        人物刷一条；真正值得提示的是「平均每张都追不上间隔」。
        """
        interval = session.interval_seconds
        span = "%d-%d" % (candidate.display_index, group[-1].display_index)
        if len(group) > 1:
            per_image = elapsed / len(group)
            if per_image > interval:
                logger.warning(
                    "session %s 第 %s 张合并发送耗时 %.1f 秒（平均每张 %.1f 秒），超过设定间隔 %d 秒；"
                    "合并发送按整条消息计时，本人物全部图片发完后会等待完整间隔",
                    session.short_id,
                    span,
                    elapsed,
                    per_image,
                    interval,
                )
            return
        if elapsed > interval:
            logger.warning(
                "session %s 第 %s 张发送耗时 %.1f 秒，超过设定间隔 %d 秒；"
                "人物内部仍连续发送；本人物全部图片发完后会等待完整间隔",
                session.short_id,
                span,
                elapsed,
                interval,
            )

    async def _heal_project_name(self, session: Session) -> None:
        """老会话可能存的是文件夹名；若路径已在登记表里，改用登记名，报告目录随之统一。"""
        registry = getattr(self.projects, "registry", None)
        if registry is None:
            return
        matched = None
        for name in registry.names():
            try:
                if registry.resolve(name) == Path(session.project_path):
                    matched = name
                    break
            except Exception:
                continue
        if matched is None or matched == session.project_name:
            return
        logger.info(
            "会话 %s 的项目名从 %s 更正为登记名 %s", session.short_id, session.project_name, matched
        )
        session.project_name = matched
        await self.store.save_session(session)

    async def _generate_report(self, session: Session, candidates: Sequence[Candidate], statistics) -> Path:
        votes = await self.store.list_votes(session.id)
        if self.config.report_mode == "single_html" and hasattr(self.report_generator, "generate_single_html"):
            return await self.report_generator.generate_single_html(
                session,
                candidates,
                statistics,
                Path(session.project_path),
                Path(self.config.output_root),
                self.image_processor,
                self.config.single_html_max_mb,
                ai_summary=session.ai_summary,
                votes=votes,
                include_participants=self.config.report_include_participants,
            )
        return await self.report_generator.generate(
            session,
            candidates,
            statistics,
            Path(session.project_path),
            Path(self.config.output_root),
            self.image_processor,
            ai_summary=session.ai_summary,
            votes=votes,
            include_participants=self.config.report_include_participants,
        )

    async def record_vote(
        self,
        session: Session,
        candidates: Sequence[Candidate],
        text: str,
        voter_id: str,
        voter_name: str,
        active_candidate: Optional[Candidate],
        reply: Optional[ReplyPayload] = None,
        message_id: Optional[str] = None,
        stamp: Optional[MessageStamp] = None,
        umo: str = "",
    ) -> Optional[VoteDecision]:
        if not same_origin(session, umo) or self.vote_activity.is_sealed(session):
            return None
        with self.vote_activity.receiving(session.group_id):
            stamp = stamp or MessageStamp(utc_now())
            waited = await self.vote_activity.wait_for_send(session.group_id)
            if self.vote_activity.is_sealed(session):
                return None
            if waited:
                candidates = await self.store.list_candidates(session.id)
            return await self._record_vote(
                session, candidates, text, voter_id, voter_name, active_candidate, reply, message_id, stamp,
            )

    async def _record_vote(
        self, session, candidates, text, voter_id, voter_name, active_candidate, reply, message_id, stamp,
    ) -> Optional[VoteDecision]:
        if not voter_id:
            return None
        if session.time_routing and reply is None:
            windows = await self.store.list_vote_windows(session.id)
            active_candidate = resolve_window(windows, {item.id: item for item in candidates}, stamp)
        # 读取窗口时可能刚好进入结算，读取后再核对截止时间和路由状态。
        routing_session = session
        if session.time_routing:
            if (session.started_at and stamp.received_at < session.started_at) or (
                session.finished_at and stamp.received_at >= session.finished_at
            ):
                logger.info("忽略投票：消息不在本场起止范围内（session=%s）", session.short_id)
                return None
            if session.status == SessionStatus.FINALIZING:
                routing_session = replace(session, status=SessionStatus.RUNNING)
            if reply is None:
                routing_session = replace(
                    routing_session,
                    active_character=character_of(active_candidate) if active_candidate is not None else None,
                )
        if (session.score_min, session.score_max) != (self.config.score_min, self.config.score_max):
            self._warn_range_mismatch(session)
        decision, skip_reason = self.router.route_with_reason(
            text, routing_session, active_candidate, {item.display_index: item for item in candidates}, reply
        )
        if decision is None:
            if skip_reason:
                logger.info("忽略投票：%s（session=%s）", skip_reason, session.short_id)
            return None
        if session.time_routing and decision.source_type == VoteSource.QUOTED_REPLY:
            quoted = next(item for item in candidates if item.id == decision.candidate_id)
            if quoted.send_status != SendStatus.SENT or not quoted.sent_at or not after_image(stamp, quoted, quoted.sent_at):
                logger.info("忽略引用投票：消息早于被引用图片或图片未成功发送（session=%s）", session.short_id)
                return None
        if self.vote_activity.is_sealed(session):
            return None
        now = utc_now()
        result = await self.store.apply_vote(
            Vote(
                id=None,
                session_id=session.id,
                candidate_id=decision.candidate_id,
                voter_id=voter_id,
                voter_name=voter_name,
                score=decision.score,
                source_type=decision.source_type,
                message_id=message_id,
                created_at=now,
                updated_at=now,
                character=decision.character,
                message_time=stamp.message_time or stamp.received_at,
                message_sequence=stamp.sequence,
                received_at=stamp.received_at,
            ),
            policy=session.vote_policy or self.config.same_user_vote_policy,
        )
        if not result.accepted:
            logger.info("忽略重复或未胜出的评分（session=%s，人物=%s）", session.short_id, decision.character)
            return None
        logger.info("记录投票 session=%s 来源=%s 覆盖=%s",
                    session.short_id, decision.source_type.value, result.previous_score is not None)
        return decision
