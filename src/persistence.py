from __future__ import annotations

import asyncio
import json
from dataclasses import asdict
from datetime import datetime, timezone
import re
import sqlite3
import uuid
from pathlib import Path
from typing import Dict, Iterable, List, Optional

from .models import (
    Candidate, ImageSelectionSnapshot, SendStatus, Session, SessionStatus, Vote, VoteSource,
    VoteWindow, VoteWriteResult,
)
from .vote_timing import vote_wins


"""配置允许的最高分（config.validate 里是 100）；votes 表的 CHECK 用它，老库按这个上限重建。"""
SCORE_UPPER_BOUND = 100

VOTES_TABLE_SCHEMA = """
CREATE TABLE IF NOT EXISTS votes (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    session_id TEXT NOT NULL REFERENCES sessions(id) ON DELETE CASCADE,
    candidate_id TEXT NOT NULL REFERENCES candidates(id) ON DELETE CASCADE,
    character_name TEXT NOT NULL,
    voter_id TEXT NOT NULL,
    voter_name TEXT NOT NULL,
    score INTEGER NOT NULL CHECK(score BETWEEN 0 AND %d),
    source_type TEXT NOT NULL,
    message_id TEXT,
    created_at TEXT,
    updated_at TEXT,
    message_time TEXT,
    message_sequence TEXT,
    received_at TEXT,
    session_character_id TEXT
);
CREATE INDEX IF NOT EXISTS idx_votes_session_candidate ON votes(session_id, candidate_id);
""" % SCORE_UPPER_BOUND


SCHEMA = """
CREATE TABLE IF NOT EXISTS sessions (
    id TEXT PRIMARY KEY,
    short_id TEXT NOT NULL,
    group_id TEXT NOT NULL,
    umo TEXT NOT NULL,
    project_name TEXT NOT NULL,
    project_path TEXT NOT NULL,
    status TEXT NOT NULL,
    interval_seconds INTEGER NOT NULL,
    final_grace_seconds INTEGER NOT NULL,
    score_min INTEGER NOT NULL DEFAULT 1,
    score_max INTEGER NOT NULL DEFAULT 10,
    active_candidate_id TEXT,
    active_character TEXT,
    current_index INTEGER NOT NULL DEFAULT 0,
    candidate_count INTEGER NOT NULL DEFAULT 0,
    character_count INTEGER NOT NULL DEFAULT 0,
    output_path TEXT,
    created_at TEXT,
    started_at TEXT,
    finished_at TEXT,
    ai_summary TEXT,
    error_message TEXT
);
CREATE INDEX IF NOT EXISTS idx_sessions_group_status ON sessions(group_id, status);

CREATE TABLE IF NOT EXISTS candidates (
    id TEXT PRIMARY KEY,
    session_id TEXT NOT NULL REFERENCES sessions(id) ON DELETE CASCADE,
    display_index INTEGER NOT NULL,
    source_relative_path TEXT NOT NULL,
    source_filename TEXT NOT NULL,
    display_title TEXT NOT NULL,
    sequence_number INTEGER,
    source_size INTEGER NOT NULL,
    character_name TEXT,
    send_status TEXT NOT NULL,
    sent_at TEXT,
    UNIQUE(session_id, display_index)
);
CREATE INDEX IF NOT EXISTS idx_candidates_session ON candidates(session_id);

CREATE TABLE IF NOT EXISTS vote_windows (
    session_id TEXT NOT NULL REFERENCES sessions(id) ON DELETE CASCADE,
    candidate_id TEXT NOT NULL REFERENCES candidates(id) ON DELETE CASCADE,
    opened_at TEXT NOT NULL,
    closed_at TEXT,
    PRIMARY KEY(session_id, candidate_id)
);


CREATE TABLE IF NOT EXISTS works (
    id TEXT PRIMARY KEY, external_work_id TEXT UNIQUE, slug TEXT, title TEXT NOT NULL,
    title_original TEXT, aliases_json TEXT NOT NULL DEFAULT '[]', source_project_id TEXT,
    project_name TEXT, project_path TEXT, editorial_status TEXT,
    community_ratings_enabled INTEGER NOT NULL DEFAULT 0, external_updated_at TEXT,
    created_at TEXT DEFAULT CURRENT_TIMESTAMP, updated_at TEXT DEFAULT CURRENT_TIMESTAMP
);
CREATE TABLE IF NOT EXISTS characters (
    id TEXT PRIMARY KEY, work_id TEXT NOT NULL REFERENCES works(id) ON DELETE CASCADE,
    external_character_id TEXT, source_character_id TEXT, name TEXT NOT NULL,
    name_original TEXT, aliases_json TEXT NOT NULL DEFAULT '[]', role_type TEXT,
    gender TEXT NOT NULL DEFAULT 'unknown', short_note TEXT, description TEXT,
    sort_order INTEGER DEFAULT 0, external_updated_at TEXT,
    created_at TEXT DEFAULT CURRENT_TIMESTAMP, updated_at TEXT DEFAULT CURRENT_TIMESTAMP,
    UNIQUE(work_id, external_character_id)
);
CREATE TABLE IF NOT EXISTS session_characters (
    id TEXT PRIMARY KEY, session_id TEXT NOT NULL REFERENCES sessions(id) ON DELETE CASCADE,
    character_id TEXT REFERENCES characters(id) ON DELETE SET NULL,
    external_character_id TEXT, source_character_id TEXT, display_name TEXT NOT NULL,
    gender TEXT NOT NULL DEFAULT 'unknown', short_note TEXT, description TEXT,
    match_status TEXT NOT NULL CHECK(match_status IN ('exact','fuzzy','manual','unmatched','local')),
    display_order INTEGER NOT NULL, is_frozen INTEGER NOT NULL DEFAULT 1,
    created_at TEXT DEFAULT CURRENT_TIMESTAMP, updated_at TEXT DEFAULT CURRENT_TIMESTAMP,
    UNIQUE(session_id, display_order)
);
CREATE TABLE IF NOT EXISTS sync_runs (
    id TEXT PRIMARY KEY, session_id TEXT NOT NULL REFERENCES sessions(id) ON DELETE CASCADE,
    mode TEXT NOT NULL CHECK(mode IN ('dry_run','commit')),
    status TEXT NOT NULL DEFAULT 'pending' CHECK(status IN ('pending','previewed','succeeded','partial','failed')),
    idempotency_key TEXT, confirmation_token TEXT, confirmation_expires_at TEXT,
    payload_digest TEXT, summary_json TEXT, error_message TEXT,
    created_at TEXT DEFAULT CURRENT_TIMESTAMP, finished_at TEXT
);
CREATE TABLE IF NOT EXISTS sync_items (
    id INTEGER PRIMARY KEY AUTOINCREMENT, sync_run_id TEXT NOT NULL REFERENCES sync_runs(id) ON DELETE CASCADE,
    session_character_id TEXT REFERENCES session_characters(id) ON DELETE SET NULL,
    external_character_id TEXT, voter_id TEXT, raw_score INTEGER, mapped_score REAL,
    outcome TEXT, detail TEXT, created_at TEXT DEFAULT CURRENT_TIMESTAMP
);
""" + VOTES_TABLE_SCHEMA


class CommittedStartCancelled(asyncio.CancelledError):
    """开场已落库，取消后不得重复消费该次预热。"""


class SQLiteStore:
    """Small async facade over SQLite, keeping SQL out of application services."""

    def __init__(self, database_path: Path):
        self.database_path = database_path.expanduser()
        self._connection: Optional[sqlite3.Connection] = None
        self._lock = asyncio.Lock()

    async def initialize(self) -> None:
        self.database_path.parent.mkdir(parents=True, exist_ok=True)
        async with self._lock:
            await asyncio.to_thread(self._initialize_sync)

    def _initialize_sync(self) -> None:
        if self._connection is None:
            self._connection = sqlite3.connect(str(self.database_path), check_same_thread=False)
            self._connection.row_factory = sqlite3.Row
            self._connection.execute("PRAGMA foreign_keys = ON")
        self._connection.executescript(SCHEMA)
        with self._connection:
            self._connection.execute("BEGIN IMMEDIATE")
            self._migrate_sync()

    def _migrate_sync(self) -> None:
        """老库补齐新增列；CREATE TABLE IF NOT EXISTS 不会改动已存在的表。"""
        connection = self._require_connection()
        additions = {
            "sync_items": (
                ("vote_id", "ALTER TABLE sync_items ADD COLUMN vote_id INTEGER"),
                ("client_item_id", "ALTER TABLE sync_items ADD COLUMN client_item_id TEXT"),
            ),
            "sync_runs": (
                ("batch_group_id", "ALTER TABLE sync_runs ADD COLUMN batch_group_id TEXT"),
                ("batch_index", "ALTER TABLE sync_runs ADD COLUMN batch_index INTEGER"),
                ("batch_total", "ALTER TABLE sync_runs ADD COLUMN batch_total INTEGER"),
                ("preview_id", "ALTER TABLE sync_runs ADD COLUMN preview_id TEXT"),
                ("payload_json", "ALTER TABLE sync_runs ADD COLUMN payload_json TEXT"),
                ("connector_origin", "ALTER TABLE sync_runs ADD COLUMN connector_origin TEXT"),
            ),
            "sessions": (
                ("work_id", "ALTER TABLE sessions ADD COLUMN work_id TEXT"),
                ("external_work_id", "ALTER TABLE sessions ADD COLUMN external_work_id TEXT"),
                ("preheat_frozen", "ALTER TABLE sessions ADD COLUMN preheat_frozen INTEGER NOT NULL DEFAULT 0"),
                ("score_min", "ALTER TABLE sessions ADD COLUMN score_min INTEGER NOT NULL DEFAULT 1"),
                # Rows predating per-session ranges used the original 1–4 scale.
                ("score_max", "ALTER TABLE sessions ADD COLUMN score_max INTEGER NOT NULL DEFAULT 4"),
                ("active_candidate_id", "ALTER TABLE sessions ADD COLUMN active_candidate_id TEXT"),
                ("active_character", "ALTER TABLE sessions ADD COLUMN active_character TEXT"),
                ("character_count", "ALTER TABLE sessions ADD COLUMN character_count INTEGER NOT NULL DEFAULT 0"),
                ("image_selection_json", "ALTER TABLE sessions ADD COLUMN image_selection_json TEXT"),
                ("time_routing", "ALTER TABLE sessions ADD COLUMN time_routing INTEGER NOT NULL DEFAULT 0"),
                ("vote_policy", "ALTER TABLE sessions ADD COLUMN vote_policy TEXT"),
            ),
            "candidates": (
                ("session_character_id", "ALTER TABLE candidates ADD COLUMN session_character_id TEXT"),
                ("source_character_id", "ALTER TABLE candidates ADD COLUMN source_character_id TEXT"),
                ("character_name", "ALTER TABLE candidates ADD COLUMN character_name TEXT"),
                ("message_id", "ALTER TABLE candidates ADD COLUMN message_id TEXT"),
                ("message_time", "ALTER TABLE candidates ADD COLUMN message_time TEXT"),
                ("message_sequence", "ALTER TABLE candidates ADD COLUMN message_sequence TEXT"),
            ),
            "votes": (
                ("session_character_id", "ALTER TABLE votes ADD COLUMN session_character_id TEXT"),
                ("character_name", "ALTER TABLE votes ADD COLUMN character_name TEXT"),
                ("message_time", "ALTER TABLE votes ADD COLUMN message_time TEXT"),
                ("message_sequence", "ALTER TABLE votes ADD COLUMN message_sequence TEXT"),
                ("received_at", "ALTER TABLE votes ADD COLUMN received_at TEXT"),
            ),
        }
        for table, columns in additions.items():
            existing = {row["name"] for row in connection.execute("PRAGMA table_info(%s)" % table)}
            for name, statement in columns:
                if name not in existing:
                    connection.execute(statement)
        connection.execute("CREATE UNIQUE INDEX IF NOT EXISTS uq_sync_preview ON sync_runs(preview_id)")
        connection.execute("CREATE INDEX IF NOT EXISTS idx_sync_batch ON sync_runs(batch_group_id,mode,batch_index)")
        connection.execute("CREATE INDEX IF NOT EXISTS idx_sync_items_run ON sync_items(sync_run_id)")
        connection.execute("UPDATE sync_items SET voter_id=NULL WHERE voter_id IS NOT NULL")
        self._clear_expired_sync(connection)
        self._migrate_votes()

    def _migrate_votes(self) -> None:
        db = self._require_connection()
        ddl = db.execute("SELECT sql FROM sqlite_master WHERE name='votes'").fetchone()[0]
        bound = re.search(r"CHECK\s*\(\s*score\s+BETWEEN\s+0\s+AND\s+(\d+)", ddl, re.I)
        # Old inline UNIQUE constraints cannot be removed with DROP INDEX.
        rebuild = any(row["origin"] == "u" for row in db.execute("PRAGMA index_list(votes)"))
        db.execute("DROP INDEX IF EXISTS uq_votes_session_character_voter")
        db.execute(
            """UPDATE votes SET character_name = COALESCE(
                   (SELECT COALESCE(c.character_name, c.display_title) FROM candidates c WHERE c.id = votes.candidate_id),
                   candidate_id)
               WHERE session_character_id IS NULL AND (character_name IS NULL OR character_name = '')"""
        )
        if not db.execute("SELECT 1 FROM sqlite_master WHERE name='uq_votes_legacy'").fetchone():
            # Only pre-character databases may have multiple image votes per person.
            db.execute("""DELETE FROM votes WHERE session_character_id IS NULL AND id NOT IN (
                SELECT MAX(id) FROM votes WHERE session_character_id IS NULL
                GROUP BY session_id, character_name, voter_id)""")
        if rebuild or (bound and int(bound.group(1)) < SCORE_UPPER_BOUND):
            db.execute("ALTER TABLE votes RENAME TO votes_legacy")
            # executescript would commit the migration before the copy succeeds.
            db.execute(VOTES_TABLE_SCHEMA.split(";")[0])
            columns = ", ".join(row["name"] for row in db.execute("PRAGMA table_info(votes)"))
            db.execute(f"INSERT INTO votes ({columns}) SELECT {columns} FROM votes_legacy")
            db.execute("DROP TABLE votes_legacy")
        db.execute("CREATE INDEX IF NOT EXISTS idx_votes_session_candidate ON votes(session_id, candidate_id)")
        db.execute("CREATE INDEX IF NOT EXISTS idx_votes_session_character ON votes(session_id, character_name)")
        db.execute("CREATE UNIQUE INDEX IF NOT EXISTS uq_votes_legacy ON votes(session_id, character_name, voter_id) "
                   "WHERE session_character_id IS NULL")
        db.execute("CREATE UNIQUE INDEX IF NOT EXISTS idx_votes_session_char_id "
                   "ON votes(session_id, session_character_id, voter_id) WHERE session_character_id IS NOT NULL")

    async def close(self) -> None:
        async with self._lock:
            if self._connection is not None:
                await asyncio.to_thread(self._connection.close)
                self._connection = None

    async def save_session(self, session: Session) -> None:
        async with self._lock:
            await asyncio.to_thread(self._save_session_sync, session)

    def _save_session_sync(self, session: Session, commit: bool = True) -> None:
        connection = self._require_connection()
        connection.execute(
            """INSERT INTO sessions (
                id, short_id, group_id, umo, project_name, project_path, status,
                interval_seconds, final_grace_seconds, score_min, score_max,
                active_candidate_id, active_character, current_index, candidate_count, character_count,
                output_path, created_at, started_at, finished_at, ai_summary, error_message, image_selection_json,
                time_routing, vote_policy, work_id, external_work_id, preheat_frozen
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(id) DO UPDATE SET
                status=excluded.status,
                project_name=excluded.project_name,
                interval_seconds=excluded.interval_seconds,
                final_grace_seconds=excluded.final_grace_seconds,
                score_min=excluded.score_min,
                score_max=excluded.score_max,
                active_candidate_id=excluded.active_candidate_id,
                active_character=excluded.active_character,
                current_index=excluded.current_index,
                candidate_count=excluded.candidate_count,
                character_count=excluded.character_count,
                output_path=excluded.output_path,
                started_at=excluded.started_at,
                finished_at=excluded.finished_at,
                ai_summary=excluded.ai_summary,
                error_message=excluded.error_message,
                time_routing=excluded.time_routing,
                vote_policy=excluded.vote_policy""",
            (
                session.id,
                session.short_id,
                session.group_id,
                session.umo,
                session.project_name,
                session.project_path,
                session.status.value,
                session.interval_seconds,
                session.final_grace_seconds,
                session.score_min,
                session.score_max,
                session.active_candidate_id,
                session.active_character,
                session.current_index,
                session.candidate_count,
                session.character_count,
                session.output_path,
                session.created_at,
                session.started_at,
                session.finished_at,
                session.ai_summary,
                session.error_message,
                json.dumps(asdict(session.image_selection), ensure_ascii=False) if session.image_selection else None,
                int(session.time_routing),
                session.vote_policy, session.work_id, session.external_work_id, int(session.preheat_frozen),
            ),
        )
        if commit:
            connection.commit()

    async def save_candidates(self, candidates: Iterable[Candidate]) -> None:
        candidates_list = list(candidates)
        async with self._lock:
            await asyncio.to_thread(self._save_candidates_sync, candidates_list)

    def _save_candidates_sync(self, candidates: List[Candidate], commit: bool = True) -> None:
        connection = self._require_connection()
        connection.executemany(
            """INSERT INTO candidates (
                id, session_id, display_index, source_relative_path, source_filename,
                display_title, sequence_number, source_size, character_name, send_status, sent_at,
                message_id, message_time, message_sequence, session_character_id, source_character_id
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(id) DO UPDATE SET
                send_status=excluded.send_status,
                sent_at=excluded.sent_at,
                message_id=excluded.message_id,
                message_time=excluded.message_time,
                message_sequence=excluded.message_sequence""",
            [
                (
                    candidate.id,
                    candidate.session_id,
                    candidate.display_index,
                    candidate.source_relative_path,
                    candidate.source_filename,
                    candidate.display_title,
                    candidate.sequence_number,
                    candidate.source_size,
                    candidate.character,
                    candidate.send_status.value,
                    candidate.sent_at,
                    candidate.message_id,
                    candidate.message_time,
                    candidate.message_sequence, candidate.session_character_id, candidate.source_character_id,
                )
                for candidate in candidates
            ],
        )
        if commit:
            connection.commit()

    async def save_send_progress(self, session: Session, candidates: Iterable[Candidate], window: Optional[VoteWindow]) -> None:
        async with self._lock:
            await self._finish_write(self._save_send_progress_sync, session, list(candidates), window)

    def _save_send_progress_sync(self, session, candidates, window) -> None:
        with self._require_connection():
            self._save_candidates_sync(candidates, commit=False)
            if window is not None:
                self._open_vote_window_sync(window, commit=False)
            self._save_session_sync(session, commit=False)

    @staticmethod
    async def _finish_write(function, *args):
        # A cancelled asyncio waiter does not stop SQLite's worker thread. Keep the
        # store lock and intake guard until the real write finishes, including at cutoff.
        task = asyncio.create_task(asyncio.to_thread(function, *args))
        try:
            return await asyncio.shield(task)
        except asyncio.CancelledError:
            while not task.done():
                try:
                    await asyncio.shield(task)
                except asyncio.CancelledError:
                    continue
            task.result()
            raise

    async def upsert_vote(self, vote: Vote, policy: str = "last_wins") -> Optional[int]:
        """写入投票；同一人同一人物已有票时返回被覆盖的分数，否则返回 None。"""
        return (await self.apply_vote(vote, policy)).previous_score

    async def apply_vote(self, vote: Vote, policy: str = "last_wins") -> VoteWriteResult:
        async with self._lock:
            return await self._finish_write(self._upsert_vote_sync, vote, policy)

    def _upsert_vote_sync(self, vote: Vote, policy: str = "last_wins") -> VoteWriteResult:
        connection = self._require_connection()
        target = connection.execute(
            "SELECT session_character_id, COALESCE(character_name, display_title) AS name "
            "FROM candidates WHERE id=? AND session_id=?", (vote.candidate_id, vote.session_id)
        ).fetchone()
        if target is None:
            raise ValueError("投票图片不属于此场次")
        stable_id = target["session_character_id"]
        character = target["name"] if stable_id else vote.character or target["name"]
        previous_row = connection.execute(
            "SELECT * FROM votes WHERE session_id=? AND voter_id=? AND session_character_id IS ? "
            "AND (? IS NOT NULL OR character_name=?)",
            (vote.session_id, vote.voter_id, stable_id, stable_id, character),
        ).fetchone()
        previous = int(previous_row["score"]) if previous_row is not None else None
        if previous_row is not None and not vote_wins(vote, self._vote_from_row(previous_row), policy):
            return VoteWriteResult(previous, False)
        connection.execute(
            """INSERT INTO votes (
                session_id, candidate_id, character_name, voter_id, voter_name, score, source_type,
                message_id, created_at, updated_at, message_time, message_sequence, received_at, session_character_id
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT DO UPDATE SET
                character_name=excluded.character_name,
                candidate_id=excluded.candidate_id,
                voter_name=excluded.voter_name,
                score=excluded.score,
                source_type=excluded.source_type,
                message_id=excluded.message_id,
                updated_at=excluded.updated_at,
                message_time=excluded.message_time,
                message_sequence=excluded.message_sequence,
                received_at=excluded.received_at""",
            (
                vote.session_id,
                vote.candidate_id,
                character,
                vote.voter_id,
                vote.voter_name,
                vote.score,
                vote.source_type.value,
                vote.message_id,
                vote.created_at,
                vote.updated_at,
                vote.message_time,
                vote.message_sequence,
                vote.received_at, stable_id,
            ),
        )
        connection.commit()
        return VoteWriteResult(previous, True)

    async def open_vote_window(self, window: VoteWindow) -> None:
        async with self._lock:
            await self._finish_write(self._open_vote_window_sync, window)

    def _open_vote_window_sync(self, window: VoteWindow, commit: bool = True) -> None:
        connection = self._require_connection()
        connection.execute(
            "INSERT OR IGNORE INTO vote_windows (session_id, candidate_id, opened_at) "
            "SELECT ?, ?, ? WHERE NOT EXISTS "
            "(SELECT 1 FROM vote_windows WHERE session_id=? AND closed_at IS NULL)",
            (window.session_id, window.candidate_id, window.opened_at, window.session_id),
        )
        if commit:
            connection.commit()

    async def close_vote_windows(self, session_id: str, closed_at: str) -> None:
        async with self._lock:
            await self._finish_write(self._close_vote_windows_sync, session_id, closed_at)

    def _close_vote_windows_sync(self, session_id: str, closed_at: str) -> None:
        connection = self._require_connection()
        connection.execute(
            "UPDATE vote_windows SET closed_at=? WHERE session_id=? AND closed_at IS NULL",
            (closed_at, session_id),
        )
        connection.commit()

    async def list_vote_windows(self, session_id: str) -> List[VoteWindow]:
        async with self._lock:
            return await asyncio.to_thread(self._list_vote_windows_sync, session_id)

    def _list_vote_windows_sync(self, session_id: str) -> List[VoteWindow]:
        return [VoteWindow(**dict(row)) for row in self._require_connection().execute(
            "SELECT * FROM vote_windows WHERE session_id=? ORDER BY opened_at, candidate_id", (session_id,)
        )]

    async def list_votes(self, session_id: str) -> List[Vote]:
        async with self._lock:
            return await asyncio.to_thread(self._list_votes_sync, session_id)

    async def purge_session(self, session_id: str) -> Dict[str, int]:
        """彻底删除一场投票的数据库记录：票、候选、会话本身。不可恢复。"""
        async with self._lock:
            return await asyncio.to_thread(self._purge_session_sync, session_id)

    def _purge_session_sync(self, session_id: str) -> Dict[str, int]:
        connection = self._require_connection()
        votes = connection.execute("DELETE FROM votes WHERE session_id = ?", (session_id,)).rowcount
        candidates = connection.execute("DELETE FROM candidates WHERE session_id = ?", (session_id,)).rowcount
        sessions = connection.execute("DELETE FROM sessions WHERE id = ?", (session_id,)).rowcount
        connection.commit()
        return {"votes": votes, "candidates": candidates, "sessions": sessions}

    def _list_votes_sync(self, session_id: str) -> List[Vote]:
        connection = self._require_connection()
        rows = connection.execute("SELECT * FROM votes WHERE session_id = ? ORDER BY id", (session_id,)).fetchall()
        return [self._vote_from_row(row) for row in rows]

    @staticmethod
    def _vote_from_row(row) -> Vote:
        return Vote(
            id=row["id"],
            session_id=row["session_id"],
            candidate_id=row["candidate_id"],
            voter_id=row["voter_id"],
            voter_name=row["voter_name"],
            score=row["score"],
            source_type=VoteSource(row["source_type"]),
            message_id=row["message_id"],
            created_at=row["created_at"],
            updated_at=row["updated_at"],
            character=row["character_name"],
            message_time=row["message_time"],
            message_sequence=row["message_sequence"],
            received_at=row["received_at"],
            session_character_id=row["session_character_id"],
        )

    async def list_candidates(self, session_id: str) -> List[Candidate]:
        async with self._lock:
            return await asyncio.to_thread(self._list_candidates_sync, session_id)

    def _list_candidates_sync(self, session_id: str) -> List[Candidate]:
        connection = self._require_connection()
        rows = connection.execute(
            """SELECT c.*, COALESCE(NULLIF(TRIM(sc.short_note), ''), sc.description) AS bio
               FROM candidates c LEFT JOIN session_characters sc
               ON sc.id=c.session_character_id AND sc.session_id=c.session_id AND sc.is_frozen=1
               WHERE c.session_id = ? ORDER BY c.display_index""", (session_id,)
        ).fetchall()
        return [
            Candidate(
                id=row["id"],
                session_id=row["session_id"],
                display_index=row["display_index"],
                source_relative_path=row["source_relative_path"],
                source_filename=row["source_filename"],
                display_title=row["display_title"],
                sequence_number=row["sequence_number"],
                source_size=row["source_size"],
                character=row["character_name"],
                session_character_id=row["session_character_id"],
                source_character_id=row["source_character_id"],
                character_bio=row["bio"],
                send_status=SendStatus(row["send_status"]),
                sent_at=row["sent_at"],
                message_id=row["message_id"],
                message_time=row["message_time"],
                message_sequence=row["message_sequence"],
            )
            for row in rows
        ]

    async def get_session(self, session_id: str) -> Optional[Session]:
        async with self._lock:
            return await asyncio.to_thread(self._get_session_sync, session_id)

    def _get_session_sync(self, session_id: str) -> Optional[Session]:
        connection = self._require_connection()
        row = connection.execute("SELECT * FROM sessions WHERE id = ?", (session_id,)).fetchone()
        return self._session_from_row(row) if row is not None else None

    async def latest_session_for_group(self, group_id: str) -> Optional[Session]:
        async with self._lock:
            return await asyncio.to_thread(self._latest_session_for_group_sync, group_id)

    async def list_sessions(self, limit: int = 50, offset: int = 0, group_id: Optional[str] = None):
        if not 1 <= limit <= 200 or offset < 0:
            raise ValueError('invalid session pagination')
        async with self._lock:
            return await asyncio.to_thread(self._list_sessions_sync, limit, offset, group_id)

    def _list_sessions_sync(self, limit, offset, group_id):
        connection = self._require_connection()
        where, values = (' WHERE group_id = ?', [group_id]) if group_id else ('', [])
        total = connection.execute('SELECT COUNT(*) FROM sessions' + where, values).fetchone()[0]
        rows = connection.execute('SELECT * FROM sessions' + where + ' ORDER BY created_at DESC, id DESC LIMIT ? OFFSET ?',
                                  values + [limit, offset]).fetchall()
        return {'total': total, 'sessions': [self._session_from_row(row) for row in rows]}

    def _latest_session_for_group_sync(self, group_id: str) -> Optional[Session]:
        connection = self._require_connection()
        row = connection.execute(
            "SELECT * FROM sessions WHERE group_id = ? ORDER BY created_at DESC, id DESC LIMIT 1", (group_id,)
        ).fetchone()
        return self._session_from_row(row) if row is not None else None

    async def list_incomplete_sessions(self) -> List[Session]:
        async with self._lock:
            return await asyncio.to_thread(self._list_incomplete_sessions_sync)

    def _list_incomplete_sessions_sync(self) -> List[Session]:
        connection = self._require_connection()
        rows = connection.execute(
            "SELECT * FROM sessions WHERE status IN (?, ?, ?, ?) ORDER BY created_at",
            (
                SessionStatus.PREPARING.value,
                SessionStatus.RUNNING.value,
                SessionStatus.PAUSED.value,
                SessionStatus.FINALIZING.value,
            ),
        ).fetchall()
        return [self._session_from_row(row) for row in rows]

    @staticmethod
    def _session_from_row(row: sqlite3.Row) -> Session:
        return Session(
            id=row["id"],
            short_id=row["short_id"],
            group_id=row["group_id"],
            umo=row["umo"],
            project_name=row["project_name"],
            project_path=row["project_path"],
            status=SessionStatus(row["status"]),
            interval_seconds=row["interval_seconds"],
            final_grace_seconds=row["final_grace_seconds"],
            score_min=row["score_min"],
            score_max=row["score_max"],
            active_candidate_id=row["active_candidate_id"],
            active_character=row["active_character"],
            current_index=row["current_index"],
            candidate_count=row["candidate_count"],
            character_count=row["character_count"],
            output_path=row["output_path"],
            created_at=row["created_at"],
            started_at=row["started_at"],
            finished_at=row["finished_at"],
            ai_summary=row["ai_summary"],
            error_message=row["error_message"],
            image_selection=ImageSelectionSnapshot(**json.loads(row["image_selection_json"])) if row["image_selection_json"] else None,
            time_routing=bool(row["time_routing"]),
            vote_policy=row["vote_policy"],
            work_id=row["work_id"],
            external_work_id=row["external_work_id"],
            preheat_frozen=bool(row["preheat_frozen"]),
        )

    def _require_connection(self) -> sqlite3.Connection:
        if self._connection is None:
            raise RuntimeError("SQLiteStore.initialize() must be awaited first")
        return self._connection

    async def source_bindings(self, external_work_id, snapshot):
        async with self._lock:
            return await asyncio.to_thread(self._source_bindings_sync, external_work_id, snapshot)

    def _source_bindings_sync(self, external_work_id, snapshot):
        rows = self._require_connection().execute(
            """SELECT c.source_character_id, c.external_character_id FROM characters c
               JOIN works w ON w.id=c.work_id WHERE w.external_work_id=?
               AND w.source_project_id IS ? AND (? IS NOT NULL OR w.project_path=?)
               AND c.source_character_id IS NOT NULL""",
            (external_work_id, snapshot.source_project_id, snapshot.source_project_id, snapshot.project_path),
        )
        return dict(rows)

    async def confirm_catalog(self, snapshot, work, characters, sources):
        async with self._lock:
            return await self._finish_write(self._confirm_catalog_sync, snapshot, work, characters, sources)

    def _confirm_catalog_sync(self, snapshot, work, characters, sources):
        with self._require_connection() as db:
            # Keep earlier bindings for sources absent from this scan of the same project.
            prior = self._source_bindings_sync(work["workId"], snapshot)
            sources = dict(sources)
            scanned = {c.source_character_id for c in snapshot.candidates}
            db.execute(
                """INSERT INTO works (id, external_work_id, slug, title, title_original, aliases_json,
                   source_project_id, project_name, project_path, editorial_status, community_ratings_enabled,
                   external_updated_at) VALUES (?,?,?,?,?,?,?,?,?,?,?,?)
                   ON CONFLICT(external_work_id) DO UPDATE SET slug=excluded.slug, title=excluded.title,
                   title_original=excluded.title_original, aliases_json=excluded.aliases_json,
                   source_project_id=excluded.source_project_id, project_name=excluded.project_name,
                   project_path=excluded.project_path, editorial_status=excluded.editorial_status,
                   community_ratings_enabled=excluded.community_ratings_enabled,
                   external_updated_at=excluded.external_updated_at, updated_at=CURRENT_TIMESTAMP""",
                (uuid.uuid4().hex, work["workId"], work.get("slug"), work.get("titleCn") or
                 work.get("titleOriginal") or snapshot.project_name, work.get("titleOriginal"),
                 json.dumps(work.get("aliases") or []), snapshot.source_project_id, snapshot.project_name,
                 snapshot.project_path, work.get("editorialStatus"), int(work.get("communityRatingsEnabled") is True),
                 work.get("updatedAt")),
            )
            work_id = db.execute("SELECT id FROM works WHERE external_work_id=?", (work["workId"],)).fetchone()[0]
            db.execute("UPDATE characters SET source_character_id=NULL WHERE work_id=?", (work_id,))
            for source_id, key in prior.items():
                if key not in sources and source_id not in scanned:
                    sources[key] = source_id
                    if key not in characters:
                        db.execute("UPDATE characters SET source_character_id=? WHERE work_id=? AND external_character_id=?",
                                   (source_id, work_id, key))
            for key, row in characters.items():
                db.execute(
                    """INSERT INTO characters (id, work_id, external_character_id, source_character_id,
                       name, name_original, aliases_json, role_type, gender, short_note, description,
                       sort_order, external_updated_at) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)
                       ON CONFLICT(work_id, external_character_id) DO UPDATE SET
                       source_character_id=excluded.source_character_id, name=excluded.name,
                       name_original=excluded.name_original, aliases_json=excluded.aliases_json,
                       role_type=excluded.role_type, gender=excluded.gender, short_note=excluded.short_note,
                       description=excluded.description, sort_order=excluded.sort_order,
                       external_updated_at=excluded.external_updated_at, updated_at=CURRENT_TIMESTAMP""",
                    (uuid.uuid4().hex, work_id, key, sources.get(key), row["name"], row.get("nameOriginal"),
                     json.dumps(row.get("aliases") or []), row.get("roleType"), row.get("gender") or "unknown",
                     row.get("shortNote"), row.get("description"), row.get("sortOrder") or 0, row.get("updatedAt")),
                )
            ids = dict(db.execute("SELECT external_character_id,id FROM characters WHERE work_id=?", (work_id,)))
            return work_id, ids

    async def create_session(self, session, candidates, bindings):
        async with self._lock:
            try:
                await self._finish_write(self._create_session_sync, session, candidates, bindings)
            except asyncio.CancelledError as exc:
                # _finish_write 已等到工作线程提交成功，持锁补记终态后才允许恢复查询。
                session.status = SessionStatus.CANCELLED
                session.finished_at = datetime.now(timezone.utc).isoformat()
                try:
                    await self._finish_write(self._save_session_sync, session)
                except asyncio.CancelledError:
                    pass  # 重复取消时写入也已完成。
                raise CommittedStartCancelled() from exc

    def _create_session_sync(self, session, candidates, bindings):
        with self._require_connection() as db:
            self._save_session_sync(session, commit=False)
            seen = set()
            for item in candidates:
                key = item.session_character_id
                if key in seen:
                    continue
                seen.add(key)
                binding = bindings.get(key, {})
                db.execute(
                    """INSERT INTO session_characters (id, session_id, character_id, external_character_id,
                       source_character_id, display_name, gender, short_note, description, match_status,
                       display_order) VALUES (?,?,?,?,?,?,?,?,?,?,?)""",
                    (key, session.id, binding.get("id"), binding.get("characterId"), item.source_character_id,
                     item.character, binding.get("gender") or "unknown", binding.get("shortNote"),
                     binding.get("description"), binding.get("match_status", "local"), len(seen)),
                )
            self._save_candidates_sync(candidates, commit=False)

    async def work_project_path(self, external_id):
        async with self._lock:
            row = self._require_connection().execute(
                "SELECT project_path FROM works WHERE external_work_id=?", (external_id,)
            ).fetchone()
            return row[0] if row else None

    async def rating_rows(self, session_id):
        async with self._lock:
            return await asyncio.to_thread(self._rating_rows_sync, session_id)

    def _rating_rows_sync(self, session_id):
        return self._require_connection().execute(
            """SELECT v.id AS vote_id, sc.external_character_id, v.session_character_id, v.voter_id, v.score,
                      v.created_at, v.updated_at
               FROM votes v JOIN session_characters sc ON sc.session_id=v.session_id AND sc.id=v.session_character_id
               WHERE v.session_id=? AND sc.is_frozen=1 AND TRIM(sc.external_character_id)<>''
               ORDER BY v.session_character_id, v.voter_id""", (session_id,)
        ).fetchall()

    async def sync_history(self, session_id):
        async with self._lock:
            return [dict(row) for row in self._require_connection().execute(
                """SELECT COALESCE(batch_group_id,id) AS sync_run_id, batch_index, batch_total, mode, status, created_at, finished_at, summary_json,
                   confirmation_expires_at FROM sync_runs WHERE session_id=? ORDER BY rowid DESC""", (session_id,)
            )]

    @staticmethod
    def _clear_expired_sync(db):
        # An in-flight commit and its preview must survive expiry until the HTTP result is saved.
        # Earlier single-run payloads used identifying item IDs and cannot be replayed.
        db.execute("""UPDATE sync_runs SET confirmation_token=NULL, payload_json=NULL,
                   status=CASE WHEN status='previewed' THEN 'failed' ELSE status END
                   WHERE status<>'pending' AND (confirmation_token IS NOT NULL OR payload_json IS NOT NULL)
                   AND NOT EXISTS (SELECT 1 FROM sync_runs AS active
                                   WHERE active.preview_id=sync_runs.id AND active.status='pending')
                   AND (batch_group_id IS NULL OR julianday(confirmation_expires_at) IS NULL
                        OR julianday(confirmation_expires_at)<=julianday('now'))""")

    async def clear_expired_sync(self):
        async with self._lock:
            with self._require_connection() as db:
                self._clear_expired_sync(db)

    async def save_sync_previews(self, batches):
        async with self._lock:
            await self._finish_write(self._save_sync_previews_sync, batches)

    def _save_sync_previews_sync(self, batches):
        with self._require_connection() as db:
            for run, items in batches:
                db.execute("""INSERT INTO sync_runs(id, session_id, mode, status, confirmation_token,
                           confirmation_expires_at, payload_digest, payload_json, connector_origin, summary_json,
                           batch_group_id, batch_index, batch_total, finished_at)
                           VALUES (?,?,'dry_run','previewed',?,?,?,?,?,?,?,?,?,CURRENT_TIMESTAMP)""", run)
                self._save_sync_items(db, run[0], items)

    @staticmethod
    def _save_sync_items(db, run_id, items):
        db.executemany("""INSERT INTO sync_items(sync_run_id, client_item_id, vote_id, session_character_id,
                       external_character_id, raw_score, mapped_score, outcome) VALUES (?,?,?,?,?,?,?,?)""",
                       ((run_id, *item) for item in items))

    async def sync_batches(self, session_id, group_id, origin, mode):
        async with self._lock:
            return self._require_connection().execute(
                """SELECT id,status,batch_total,summary_json,confirmation_expires_at FROM sync_runs
                   WHERE session_id=? AND batch_group_id=? AND connector_origin=? AND mode=? ORDER BY batch_index""",
                (session_id, group_id, origin, mode)).fetchall()

    async def sync_item_rows(self, run_id):
        async with self._lock:
            return self._require_connection().execute(
                """SELECT client_item_id,vote_id,session_character_id,external_character_id,raw_score,mapped_score,outcome
                   FROM sync_items WHERE sync_run_id=? ORDER BY id""", (run_id,)).fetchall()

    async def reserve_sync(self, session_id, preview_id, origin, now):
        async with self._lock:
            return await self._finish_write(self._reserve_sync_sync, session_id, preview_id, origin, now)

    def _reserve_sync_sync(self, session_id, preview_id, origin, now):
        with self._require_connection() as db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute("""SELECT * FROM sync_runs WHERE id=? AND session_id=? AND mode='dry_run'
                              AND status='previewed' AND connector_origin=? AND confirmation_expires_at>?""",
                             (preview_id, session_id, origin, now)).fetchone()
            if not row:
                raise ValueError("预览无效、已提交或已过期，请重新预览")
            db.execute("""INSERT INTO sync_runs(id,session_id,preview_id,mode,status,idempotency_key,
                       payload_json,payload_digest,connector_origin,confirmation_expires_at,batch_group_id,batch_index,batch_total)
                       VALUES (?,?,?,'commit','pending',?,?,?,?,?,?,?,?) ON CONFLICT(preview_id) DO NOTHING""",
                       (uuid.uuid4().hex, session_id, preview_id, str(uuid.uuid4()), row["payload_json"],
                        row["payload_digest"], origin, row["confirmation_expires_at"], row["batch_group_id"],
                        row["batch_index"], row["batch_total"]))
            db.execute("UPDATE sync_runs SET status='pending',finished_at=NULL,error_message=NULL WHERE preview_id=?",
                       (preview_id,))
            return db.execute("SELECT * FROM sync_runs WHERE preview_id=?", (preview_id,)).fetchone()

    async def finish_sync(self, run, status, summary, items):
        async with self._lock:
            await self._finish_write(self._finish_sync_sync, run, status, summary, items)

    def _finish_sync_sync(self, run, status, summary, items):
        with self._require_connection() as db:
            changed = db.execute("""UPDATE sync_runs SET status=?,summary_json=?,finished_at=CURRENT_TIMESTAMP,
                                 error_message=? WHERE id=? AND status='pending'""",
                                 (status, json.dumps(summary), None if items else "提交未确认，可重试", run["id"]))
            if changed.rowcount and items:
                self._save_sync_items(db, run["id"], items)
                db.execute("""UPDATE sync_runs SET status='succeeded',confirmation_token=NULL,payload_json=NULL
                           WHERE id=?""", (run["preview_id"],))
                db.execute("UPDATE sync_runs SET confirmation_token=NULL,payload_json=NULL WHERE id=?", (run["id"],))
