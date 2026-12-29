"""Administrator review before a session. Only server-side catalogue data is frozen."""
import asyncio
import re
import secrets
import time
from dataclasses import dataclass
from difflib import SequenceMatcher

from .external_connector import ExternalConnector
from .models import SourceCharacter
from .project_scanner import source_key


def _fingerprint(snapshot):
    return (snapshot.project_path, snapshot.source_project_id, snapshot.project_name,
            snapshot.external_work_id, tuple(sorted(snapshot.character_catalog.items())),
            tuple((c.id, source_key(c), c.character) for c in snapshot.candidates))


def _normalize(value):
    return "".join((value or "").casefold().split())


def _match_keys(characters):
    result = {}
    for key, row in characters.items():
        names = [row["name"], row.get("nameOriginal"), *(row.get("aliases") or [])]
        names = [name.strip() for name in names if name and name.strip()]
        first = {_normalize(re.split(r"[\s·・_-]+", name, maxsplit=1)[0]) for name in names}
        result[key] = ({_normalize(name) for name in names}, first)
    return result


def _suggest(name, source, previous, characters):
    if previous in characters:
        return previous, "exact", 4

    queries = {_normalize(name), _normalize(source.original_name)} - {""}
    exact = queries.union(map(_normalize, source.aliases))
    hits = [key for key, (names, _) in characters.items() if names & exact]
    if hits:
        return (hits[0], "exact", 3) if len(hits) == 1 else (None, "unmatched", 0)

    short = {query for query in queries if len(query) >= 2}
    hits = [key for key, (_, first) in characters.items() if first & short]
    if len(hits) == 1:
        return hits[0], "fuzzy", 2

    best, winners = 0, set()
    for key, (names, _) in characters.items():
        for query in queries:
            for target in names:
                length = min(len(query), len(target))
                # A single insertion into a three-letter name already scores 0.857.
                if length <= 3:
                    continue
                score = SequenceMatcher(None, query, target).ratio()
                if score < (0.84 if length <= 5 else 0.78):
                    continue
                if score > best:
                    best, winners = score, {key}
                elif score == best:
                    winners.add(key)
    if len(winners) == 1:
        return winners.pop(), "fuzzy", 1
    return None, "unmatched", 0


def _resolve_collisions(items):
    groups = {}
    for item in items:
        target = item["external_character_id"]
        if target is not None:
            groups.setdefault(target, []).append(item)
    for group in groups.values():
        if len(group) < 2:
            continue
        exact = [item for item in group if item["match_status"] == "exact"]
        winner = exact[0] if len(exact) == 1 else None
        for item in group:
            if item is not winner:
                item.update(external_character_id=None, match_status="unmatched")


def _catalog(rows, key):
    if not isinstance(rows, list):
        raise ValueError("外部候选列表格式错误")
    result = {}
    for row in rows:
        if not isinstance(row, dict) or not isinstance(row.get(key), str) or not row[key].strip() or row[key] in result:
            raise ValueError("外部编号缺失或重复")
        if key == "characterId" and not (isinstance(row.get("name"), str) and row["name"].strip()):
            raise ValueError("角色名称无效")
        aliases = row.get("aliases") or []
        if not isinstance(aliases, list) or any(not isinstance(n, str) for n in aliases):
            raise ValueError("外部别名无效")
        for field in ("nameOriginal", "shortNote", "description", "gender", "roleType",
                      "updatedAt", "slug", "titleCn", "titleOriginal", "editorialStatus"):
            if row.get(field) is not None and not isinstance(row[field], str):
                raise ValueError("外部资料格式无效")
        result[row[key]] = row
    return result


@dataclass(frozen=True)
class ConfirmedPreheat:
    fingerprint: tuple
    work_id: str
    external_work_id: str
    bindings: dict

    @property
    def project_path(self):
        return self.fingerprint[0]

    def validate(self, snapshot):
        if self.fingerprint != _fingerprint(snapshot):
            raise ValueError("项目已变化，请重新预热")


class PreheatService:
    def __init__(self, plugin):
        self.plugin = plugin
        self._reviews = {}

    def _remember(self, value, config):
        while len(self._reviews) >= 16:
            self._reviews.pop(next(iter(self._reviews)))
        key = secrets.token_urlsafe(24)
        self._reviews[key] = (time.monotonic() + 1800, config, value)
        return key

    def _lookup(self, key, confirmed):
        if isinstance(key, str) and key in self._reviews:
            until, config, value = self._reviews[key]
            if (time.monotonic() < until and self.plugin.settings == config
                    and isinstance(value, ConfirmedPreheat) == confirmed):
                return value
        raise ValueError("预热已过期或配置已变化，请重新预览")

    async def _scan(self, project):
        if not isinstance(project, str) or not project.strip():
            raise ValueError("请选择项目")
        projects = self.plugin.project_service
        recursive = projects.resolve_options(project).get("recursive", self.plugin.settings.recursive_scan)
        snapshot = await asyncio.to_thread(projects.inspect, project, recursive)
        if not snapshot.candidates:
            raise ValueError("项目中没有可用图片")
        return snapshot

    async def preview(self, body):
        config = self.plugin.settings
        connector = ExternalConnector(config)
        project = body.get("project")
        snapshot = await self._scan(project)
        selected = body.get("external_work_id") or snapshot.external_work_id
        if selected is not None and not isinstance(selected, str):
            raise ValueError("作品编号无效")
        result = await connector.match(selected, snapshot.project_name)
        works = _catalog(result.get("items"), "workId")
        if selected and selected not in works:
            raise ValueError("找不到指定作品")
        response = dict(work_candidates=list(works.values()), work=None, items=[], character_candidates=[])
        if not works:
            return response
        work_id = selected or next(iter(works))
        data = await connector.characters(work_id)
        work = data.get("work")
        if not isinstance(work, dict) or work.get("workId") != work_id:
            raise ValueError("角色列表所属作品不一致")
        work = {**works[work_id], **work}
        _catalog([work], "workId")
        characters = _catalog(data.get("characters"), "characterId")
        previous = await self.plugin.store.source_bindings(work_id, snapshot)
        match_keys = _match_keys(characters)
        items = {}
        for candidate in snapshot.candidates:
            key = source_key(candidate)
            if key not in items:
                name = candidate.character or candidate.display_title
                source = snapshot.character_catalog.get(candidate.source_character_id, SourceCharacter())
                target, status, _ = _suggest(name, source, previous.get(candidate.source_character_id), match_keys)
                items[key] = dict(key=key, source_character_id=candidate.source_character_id,
                                  display_name=name, external_character_id=target, match_status=status)
        _resolve_collisions(items.values())
        review = (project, _fingerprint(snapshot), work, characters, items)
        return dict(response, work=work, items=list(items.values()), character_candidates=list(characters.values()),
                    preview_id=self._remember(review, config))

    async def confirm(self, body):
        config = self.plugin.settings
        project, fingerprint, work, characters, items = self._lookup(body.get("preview_id"), False)
        if body.get("project", project) != project or body.get("external_work_id", work["workId"]) != work["workId"]:
            raise ValueError("请先预览所选作品")
        snapshot = await self._scan(project)
        if _fingerprint(snapshot) != fingerprint:
            raise ValueError("项目已变化，请重新预览")
        overrides = body.get("items", [])
        if not isinstance(overrides, list):
            raise ValueError("角色绑定格式无效")
        choices = {}
        for row in overrides:
            if not isinstance(row, dict) or not isinstance(row.get("key"), str) or "external_character_id" not in row:
                raise ValueError("请提供角色键与绑定编号")
            key = row["key"]
            if key not in items or key in choices:
                raise ValueError("角色键无效或重复")
            choices[key] = row["external_character_id"]
        bindings, sources = {}, {}
        for key, item in items.items():
            target = choices.get(key, item["external_character_id"])
            if target is None or target == "":
                bindings[key] = {"match_status": "unmatched"}
                continue
            if not isinstance(target, str) or target not in characters or target in sources:
                raise ValueError("角色编号无效或重复绑定，请手工核对")
            sources[target] = item["source_character_id"]
            status = item["match_status"] if target == item["external_character_id"] else "manual"
            bindings[key] = dict(characters[target], match_status=status)
        work_id, ids = await self.plugin.store.confirm_catalog(snapshot, work, characters, sources)
        for binding in bindings.values():
            binding["id"] = ids.get(binding.get("characterId"))
        confirmed = ConfirmedPreheat(fingerprint, work_id, work["workId"], bindings)
        self._reviews.pop(body["preview_id"], None)
        return {"preheat_id": self._remember(confirmed, config), "external_work_id": work["workId"]}

    def confirmed(self, key):
        return self._lookup(key, True)
