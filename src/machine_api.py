"""Signed, allowlisted machine operations. No access to Dashboard dispatch."""
import asyncio
import hashlib
import hmac
import inspect
import json
import re
import time

from .project_scanner import _read_manifest
from .report_generator import PLUGIN_NAME


def _project_name(projects, external_id, stored):
    matches = {}
    for name in (*projects.list_registered(), *projects.list_projects()):
        try:
            path = projects.resolve_project_path(name)
        except (ValueError, FileNotFoundError, PermissionError):
            continue
        project = _read_manifest(path).get("project")
        declared = project.get("externalWorkId") if isinstance(project, dict) else None
        if declared == external_id or (not declared and str(path) == stored):
            matches.setdefault(path, name)
    if len(matches) != 1:
        raise ValueError("未找到唯一的本地项目")
    return next(iter(matches.values()))


async def _body(request, method):
    for attr in ("get_data", "raw_body", "body", "data"):
        value = getattr(request, attr, None)
        if callable(value):
            value = value()
        if inspect.isawaitable(value):
            value = await value
        if isinstance(value, (bytes, bytearray)):
            return bytes(value)
    if method == "GET" and not request.headers.get("Content-Length") and not request.headers.get("Transfer-Encoding"):
        return b""
    raise PermissionError("无法验证原始请求")


class MachineAPI:
    def __init__(self, workspace):
        self.workspace = workspace
        self.plugin = workspace.plugin
        self.service = workspace.service
        self.nonces = {}

    def authorize_machine(self, method, canonical_target, raw_body):
        cfg = self.plugin.settings
        secret = cfg.machine_api_secret
        if not self.workspace.ready or cfg.machine_api_enabled is not True or len(secret.strip()) < 16:
            raise PermissionError("机器接口不可用")
        headers = {k.lower(): v for k, v in self.workspace.web.request.headers.items()}
        timestamp = headers.get("x-vote-timestamp", "")
        nonce = headers.get("x-vote-nonce", "")
        signature = headers.get("x-vote-signature", "")
        skew = cfg.machine_api_max_skew_seconds
        now = time.time()
        if (not re.fullmatch("[0-9]{1,12}", timestamp) or abs(now - int(timestamp)) > skew
                or not re.fullmatch("[!-~]{16,128}", nonce) or not re.fullmatch("[0-9a-fA-F]{64}", signature)):
            raise PermissionError("签名无效")
        message = f"{method.upper()}\n{canonical_target}\n{timestamp}\n{nonce}\n{hashlib.sha256(raw_body).hexdigest()}"
        expected = hmac.new(secret.encode(), message.encode(), hashlib.sha256).hexdigest()
        if not hmac.compare_digest(signature.lower(), expected):
            raise PermissionError("签名无效")
        self.nonces = {n: expiry for n, expiry in self.nonces.items() if expiry > now}
        if nonce in self.nonces or len(self.nonces) >= 8192:
            raise PermissionError("重复请求或请求过多")
        self.nonces[nonce] = now + 2 * skew + 60

    def _allowed(self, umo):
        cfg = self.plugin.settings
        match = isinstance(umo, str) and re.fullmatch(r"([^:\s]+):GroupMessage:([0-9]+)", umo)
        if (not match or umo not in cfg.machine_api_allowed_umos
                or (cfg.allowed_group_ids and match[2] not in cfg.allowed_group_ids)):
            raise PermissionError("群不在白名单")
        return match.groups()

    async def groups(self):
        groups = []
        for row in await self.service.groups(refresh=True):
            try:
                platform, group = self._allowed(row["umo"])
            except PermissionError:
                continue
            if platform == row["platform"] and group == row["id"]:
                groups.append(dict(umo=row["umo"], group_id=group, platform_id=platform, name=row["name"]))
        return groups

    @staticmethod
    def _summary(session):
        return dict(session_id=session.id, short_id=session.short_id, status=session.status.value,
                    group_id=session.group_id, umo=session.umo, external_work_id=session.external_work_id,
                    character_count=session.character_count, candidate_count=session.candidate_count,
                    preheat_frozen=session.preheat_frozen)

    @staticmethod
    def _session_id(value):
        if not isinstance(value, str) or not re.fullmatch(r"[A-Za-z0-9_-]{1,120}", value):
            raise ValueError("场次编号无效")
        return value

    async def session(self, session_id):
        session = await self.plugin.store.get_session(self._session_id(session_id))
        if not session:
            raise FileNotFoundError()
        _, group = self._allowed(session.umo)
        if group != session.group_id:
            raise PermissionError()
        return dict(self._summary(session), current_index=session.current_index, started_at=session.started_at,
                    finished_at=session.finished_at, error_message="场次发生错误" if session.error_message else None)

    async def start(self, body):
        if not isinstance(body, dict) or set(body) - {"umo", "external_work_id", "gender_filter", "interval_seconds"}:
            raise ValueError("开场参数无效")
        umo = body.get("umo")
        platform_id, group_id = self._allowed(umo)
        config = self.plugin.settings
        work = body.get("external_work_id")
        gender = body.get("gender_filter", "all")
        interval = body.get("interval_seconds")
        if (not isinstance(work, str) or not work.strip()
                or gender not in ("all", "female", "male", "futa", "non_binary", "other")
                or (interval is not None and (type(interval) is not int or interval <= 0))):
            raise ValueError("开场参数无效")
        async with self.service.lock:
            if not self.workspace.ready or self.plugin.settings != config or not config.machine_api_enabled:
                raise PermissionError()
            if sum(g["umo"] == umo for g in await self.groups()) != 1:
                raise PermissionError("目标群不可用")
            store = self.plugin.store
            if any(s.group_id == group_id for s in await store.list_incomplete_sessions()):
                raise ValueError("群内已有场次")
            stored = await store.work_project_path(work)
            project = await asyncio.to_thread(_project_name, self.plugin.project_service, work, stored)
            preheat = self.service.preheat
            preview = await preheat.preview(dict(project=project, external_work_id=work))
            if not preview.get("preview_id"):
                raise ValueError("作品无法匹配")
            if gender != "all":
                eligible = {row["characterId"] for row in preview["character_candidates"] if row.get("gender") == gender}
                if not any(row["external_character_id"] in eligible for row in preview["items"]):
                    raise ValueError("筛选后没有可用角色")
            confirmed = await preheat.confirm(dict(preview_id=preview["preview_id"]))
            binding = preheat.confirmed(confirmed["preheat_id"])
            if not self.workspace.ready or sum(g["umo"] == umo for g in await self.groups()) != 1:
                raise PermissionError()
            getter = getattr(self.plugin.context, "get_platform_inst", None)
            if callable(getter):
                platform = getter(platform_id)
                if platform is None or platform.meta().id != platform_id:
                    raise PermissionError()
            if config != self.plugin.settings:
                raise PermissionError()
            session = await self.service.app.start_session(group_id, umo, project, preheat=binding,
                                                           gender_filter=gender, interval_seconds=interval)
            return self._summary(session)

    def register(self):
        web = self.workspace.web
        for target, method in (("/machine/groups", "GET"), ("/machine/sessions/start", "POST"),
                               ("/machine/session", "GET")):
            async def handler(_target=target, _method=method):
                try:
                    self.plugin._ensure_config()
                    request = web.request
                    if not self.workspace.ready or self.plugin.settings.machine_api_enabled is not True:
                        raise PermissionError()
                    session_id = request.query.get("session_id", "")
                    canonical = _target
                    if _target == "/machine/session":
                        canonical += "?session_id=" + self._session_id(session_id)
                    raw = await _body(request, _method)
                    if len(raw) > 16384:
                        raise PermissionError()
                    self.authorize_machine(_method, canonical, raw)
                    if _target == "/machine/groups":
                        result = await self.groups()
                    elif _target == "/machine/session":
                        result = await self.session(session_id)
                    else:
                        result = await self.start(json.loads(raw))
                    return web.json_response({"status": "ok", "data": result})
                except PermissionError:
                    return web.error_response("机器请求未授权", status_code=403)
                except FileNotFoundError:
                    return web.error_response("项目或场次不存在", status_code=404)
                except ValueError:
                    return web.error_response("参数、项目匹配或开场条件无效", status_code=400)
                except Exception:
                    return web.error_response("机器服务不可用", status_code=503)
            self.plugin.context.register_web_api("/" + PLUGIN_NAME + target, handler, [method], "Signed vote API")
            self.workspace.handlers.append(handler)
