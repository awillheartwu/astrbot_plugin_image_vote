"""Explicit rating preview and durable, idempotent submission."""
import asyncio
import hashlib
import json
import re
import uuid
from collections import Counter
from datetime import datetime, timezone

from .external_connector import ExternalConnector
from .models import SessionStatus


BATCH_SIZE = 500


def _iso(value):
    if not isinstance(value, str):
        raise ValueError("同步时间缺失")
    try:
        stamp = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        raise ValueError("同步时间无效") from None
    if stamp.tzinfo is None:
        raise ValueError("同步时间缺少时区")
    return stamp.astimezone(timezone.utc).isoformat(timespec="microseconds")


def _now():
    return datetime.now(timezone.utc).isoformat(timespec="microseconds")


def _results(response, mapping):
    rows = response.get("items", response.get("results"))
    if not isinstance(rows, list) or len(rows) != len(mapping):
        raise ValueError("同步结果数量不一致")
    indexed = {r["itemId"]: r for r in rows if isinstance(r, dict) and isinstance(r.get("itemId"), str)}
    items, public = [], []
    for item_id, (vote_id, sc_id, character_id, raw_score) in mapping.items():
        row = indexed.get(item_id, {})
        outcome = row.get("outcome") or row.get("status")
        mapped = row.get("mappedScore")
        if (not isinstance(outcome, str) or not re.fullmatch(r"[A-Za-z_]{1,64}", outcome)
                or (mapped is not None and type(mapped) not in (int, float))):
            raise ValueError("同步结果格式错误")
        if raw_score == 0 and outcome != "SKIPPED_ZERO":
            raise ValueError("服务未确认跳过零分")
        items.append((item_id, vote_id, sc_id, character_id, raw_score, mapped, outcome))
        public.append(dict(session_character_id=sc_id, character_id=character_id,
                           raw_score=raw_score, mapped_score=mapped, outcome=outcome))
    summary = response.get("summary") or {}
    if not isinstance(summary, dict):
        raise ValueError("同步摘要格式错误")
    counts = {k: v for k, v in summary.items() if re.fullmatch(r"[a-zA-Z_]{1,64}", k) and type(v) is int}
    return counts, items, public


class SyncService:
    def __init__(self, plugin):
        self.plugin = plugin
        self.lock = asyncio.Lock()

    async def _session(self, session_id):
        if not isinstance(session_id, str) or not session_id:
            raise ValueError("请指定场次")
        session = await self.plugin.store.get_session(session_id)
        if not session or session.status != SessionStatus.COMPLETED:
            raise ValueError("仅已完成场次可同步")
        if not session.preheat_frozen or not (session.external_work_id or "").strip():
            raise ValueError("本地或未冻结场次不可同步")
        if session.score_max != 10 or session.score_min not in (0, 1):
            raise ValueError("同步仅支持 0–10 或 1–10 分制")
        return session

    async def preview(self, session_id):
        await self.plugin.store.clear_expired_sync()
        session = await self._session(session_id)
        client = ExternalConnector(self.plugin.settings)
        items, mapping = [], {}
        for row in await self.plugin.store.rating_rows(session_id):
            voter = row["voter_id"]
            if not re.fullmatch("[0-9]{5,15}", voter):
                continue
            if not 0 <= row["score"] <= 10:
                raise ValueError("存在无效评分")
            item_id = uuid.uuid4().hex
            mapping[item_id] = (row["vote_id"], row["session_character_id"], row["external_character_id"], row["score"])
            items.append(dict(itemId=item_id,
                              characterId=row["external_character_id"], voterQqId=voter, rawScore=int(row["score"]),
                              votedAt=_iso(row["updated_at"] or row["created_at"] or session.finished_at)))
        if not items:
            raise ValueError("没有符合条件的已绑定角色评分")
        group_id = uuid.uuid4().hex
        total = (len(items) + BATCH_SIZE - 1) // BATCH_SIZE
        batches, public, summary, expiries = [], [], Counter(), []
        for index in range(total):
            chunk = items[index * BATCH_SIZE:(index + 1) * BATCH_SIZE]
            payload = dict(dryRun=True, workId=session.external_work_id, externalSessionId=session_id,
                           sessionFinishedAt=_iso(session.finished_at), items=chunk)
            response = await client.sync_character_ratings(payload)
            counts, results, shown = _results(response, {i["itemId"]: mapping[i["itemId"]] for i in chunk})
            token = response.get("confirmationToken")
            expiry = _iso(response.get("confirmationExpiresAt") or response.get("expiresAt"))
            if not isinstance(token, str) or not token or expiry <= _now():
                raise ValueError("未取得有效的同步确认凭据")
            frozen = json.dumps(dict(payload, dryRun=False, confirmationToken=token),
                                sort_keys=True, separators=(",", ":"))
            digest = hashlib.sha256(frozen.encode()).hexdigest()
            run = (uuid.uuid4().hex, session_id, token, expiry, digest, frozen, client.base,
                   json.dumps(counts), group_id, index + 1, total)
            batches.append((run, results))
            summary.update(counts)
            public.extend(shown)
            expiries.append(expiry)
        if min(expiries) <= _now():
            raise ValueError("预览已过期")
        await self.plugin.store.save_sync_previews(batches)
        return dict(sync_run_id=group_id, work_id=session.external_work_id, session_id=session_id,
                    summary=dict(summary), items=public, confirmation_expires_at=min(expiries), batch_count=total)

    async def _commit_batch(self, client, session_id, preview_id):
        store = self.plugin.store
        run = await store.reserve_sync(session_id, preview_id, client.base, _now())
        try:
            frozen = run["payload_json"]
            if hashlib.sha256(frozen.encode()).hexdigest() != run["payload_digest"]:
                raise ValueError("同步快照已损坏")
            payload = json.loads(frozen)
            mapping = {row[0]: tuple(row[1:5]) for row in await store.sync_item_rows(preview_id)}
            if not mapping or list(mapping) != [i["itemId"] for i in payload["items"]]:
                raise ValueError("同步映射不一致")
            response = await client.sync_character_ratings(payload, run["idempotency_key"])
            summary, results, _ = _results(response, mapping)
        except Exception:
            await store.finish_sync(run, "failed", {}, [])
            raise ValueError("未确认提交结果，请在过期前使用原预览重试") from None
        errors = sum(item[-1].upper().startswith(("FAILED", "ERROR", "REJECTED", "INVALID")) for item in results)
        errors = max(errors, summary.get("failed", 0), summary.get("failedCount", 0))
        status = "failed" if errors >= len(results) else "partial" if errors else "succeeded"
        await store.finish_sync(run, status, summary, results)

    async def commit(self, session_id, sync_run_id):
        store = self.plugin.store
        await store.clear_expired_sync()
        if not isinstance(sync_run_id, str) or not sync_run_id:
            raise ValueError("请指定同步预览")
        async with self.lock:
            session = await self._session(session_id)
            client = ExternalConnector(self.plugin.settings)
            args = (session_id, sync_run_id, client.base)
            batches = await store.sync_batches(*args, "dry_run")
            pending = [row for row in batches if row["status"] != "succeeded"]
            if (not pending or len(batches) != batches[0]["batch_total"]
                    or any(row["status"] != "previewed" or row["confirmation_expires_at"] <= _now() for row in pending)):
                raise ValueError("预览无效、已提交或已过期，请重新预览")
            for batch in pending:
                await self._commit_batch(client, session_id, batch["id"])
            completed = await store.sync_batches(*args, "commit")
            summary, public = Counter(), []
            for batch in completed:
                summary.update(json.loads(batch["summary_json"]))
                for row in await store.sync_item_rows(batch["id"]):
                    public.append(dict(session_character_id=row["session_character_id"],
                                       character_id=row["external_character_id"], raw_score=row["raw_score"],
                                       mapped_score=row["mapped_score"], outcome=row["outcome"]))
            statuses = {batch["status"] for batch in completed}
            status = next(iter(statuses)) if len(statuses) == 1 else "partial"
            return dict(sync_run_id=sync_run_id, session_id=session_id, work_id=session.external_work_id,
                        batch_count=len(batches), status=status, summary=dict(summary), items=public)

    async def history(self, session_id):
        await self.plugin.store.clear_expired_sync()
        if not isinstance(session_id, str) or not session_id:
            raise ValueError("请指定场次")
        rows = await self.plugin.store.sync_history(session_id)
        for row in rows:
            row["summary"] = json.loads(row.pop("summary_json") or "{}")
        return rows
