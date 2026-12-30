"""Chat-only selection and one-shot handoff to the voting application."""
import re
from dataclasses import dataclass
from pathlib import Path

from .persistence import CommittedStartCancelled
from .session_manager import SessionManagerClosed


USAGE = "用法：/vote preheat [preview] <项目名> [--work <外部作品ID>]"


def _parse(text):
    mode = re.match(r"preview(?:\s+|$)", text, re.I)
    if mode:
        text = text[mode.end():]
    parts = re.split(r"\s+(?=--)", text)
    project = parts[0].strip()
    if not project or project.startswith("--") or len(parts) > 2:
        raise ValueError(USAGE)
    work = None
    if len(parts) == 2:
        option = parts[1].split()
        if len(option) != 2 or option[0] != "--work" or option[1].startswith("--"):
            raise ValueError(USAGE)
        work = option[1]
    return bool(mode), project, work


def _short(value, limit=32):
    text = " ".join(value.split())
    return text if len(text) <= limit else text[:limit] + "…"


def _work_label(work):
    titles = dict.fromkeys(_short(work[k]) for k in ("titleCn", "titleOriginal") if work.get(k))
    return "%s（workId=%s）" % (" / ".join(titles) or "未命名作品", _short(work["workId"], 64))


def _summary(project, preview, explicit, preview_only):
    items = preview["items"]
    fuzzy = [row for row in items if row["match_status"] == "fuzzy"]
    missing = [row for row in items if row["match_status"] == "unmatched"]
    lines = [
        "预热%s：%s" % ("预览" if preview_only else "确认", project),
        "外部作品：" + _work_label(preview["work"]),
        "总计 %d 人：精确 %d / 模糊 %d / 未匹配 %d" % (
            len(items), len(items) - len(fuzzy) - len(missing), len(fuzzy), len(missing)),
    ]
    works = preview["work_candidates"]
    if not explicit and len(works) > 1:
        lines.append("候选作品（追加 --work <workId> 切换）：")
        lines.extend(_work_label(work) for work in works[:3])
    names = {row["characterId"]: row["name"] for row in preview["character_candidates"]}
    for label, rows in (("模糊", fuzzy), ("未匹配", missing)):
        if not rows:
            continue
        entries = []
        for row in rows[:10]:
            name = _short(row["display_name"], 16)
            target = names.get(row["external_character_id"])
            entries.append(name + ("→" + _short(target, 16) if target else ""))
        suffix = "…等共 %d 人" % len(rows) if len(rows) > 10 else ""
        lines.append(label + "：" + "、".join(entries) + suffix)
    if preview_only:
        lines.append("仅预览，未保存。确认请去掉 preview 后重发。")
    else:
        lines.append("已就绪，管理员可在 30 分钟内在目标群发送 /vote %s 开投。单个角色改绑请前往网页控制台。" % project)
    return "\n".join(lines)


@dataclass(frozen=True)
class Pending:
    project: str
    key: str
    label: str


class PreheatCommand:
    def __init__(self, plugin):
        self.plugin = plugin
        self.pending = {}
        self.starting = set()

    async def run(self, text):
        try:
            preview_only, project, work = _parse(text)
            service = self.plugin.preheat
            preview = await service.preview(dict(project=project, external_work_id=work))
            if not preview["work"]:
                return "项目 %s 未匹配到外部作品，请追加 --work <外部作品ID> 重试。" % project
            summary = _summary(project, preview, work, preview_only)
            if not preview_only:
                result = await service.confirm(dict(preview_id=preview["preview_id"]))
                key = result["preheat_id"]
                path = Path(service.confirmed(key).project_path).resolve()
                for old, entry in list(self.pending.items()):
                    if entry.project == project:
                        del self.pending[old]
                self.pending[path] = Pending(project, key, _work_label(preview["work"]))
            return summary
        except FileNotFoundError:
            return "预热失败：找不到项目，请用 /vote list 核对项目名。"
        except ValueError as exc:
            return "预热失败：%s" % exc
        except Exception:
            return "预热失败，请检查项目、外部连接器和存储状态。"

    def _invalidate(self, path, entry, project):
        if self.pending.get(path) is not entry:
            return ValueError("待用预热已更新，请核对后重试。")
        del self.pending[path]
        return ValueError(
            "上次预热已失效或项目、配置已变化，已清除待用记录。"
            "请重新执行 /vote preheat %s，或再次发送 /vote %s 按普通模式开投。" % (project, project)
        )

    async def start(self, group_id, umo, project):
        start = self.plugin.application.start_session
        if not self.pending:
            return await start(group_id, umo, project), ""
        path = self.plugin.project_service.resolve_project_path(project).resolve()
        entry = self.pending.get(path)
        if entry is None:
            for old_path, item in self.pending.items():
                if item.project == project:
                    raise self._invalidate(old_path, item, project)
            return await start(group_id, umo, project), ""
        if path in self.starting:
            raise ValueError("该项目正在使用预热结果开投，请稍后再试。")
        try:
            confirmed = self.plugin.preheat.confirmed(entry.key)
        except ValueError as exc:
            raise self._invalidate(path, entry, project) from exc
        self.starting.add(path)
        try:
            session = await start(group_id, umo, project, preheat=confirmed)
        except (CommittedStartCancelled, SessionManagerClosed):
            if self.pending.get(path) is entry:
                del self.pending[path]
            raise
        except ValueError as exc:
            if not str(exc).startswith("项目已变化"):
                raise
            raise self._invalidate(path, entry, project) from exc
        finally:
            self.starting.remove(path)
        if self.pending.get(path) is entry:
            del self.pending[path]
        count = sum(bool(row.get("characterId")) for row in confirmed.bindings.values())
        return session, "\n已应用预热：%s，已匹配 %d 人" % (entry.label, count)
