"""SQLite 저장소: 대화(세션), 메시지, 첨부파일."""

import asyncio
import uuid
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import aiosqlite

SCHEMA = """
CREATE TABLE IF NOT EXISTS conversations (
    id         TEXT PRIMARY KEY,
    title      TEXT NOT NULL,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS messages (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    conversation_id TEXT NOT NULL REFERENCES conversations(id) ON DELETE CASCADE,
    role            TEXT NOT NULL CHECK (role IN ('user', 'assistant')),
    content         TEXT NOT NULL,
    -- streaming: 생성 중, done: 완료, stopped: 중간에 멈춤, error: 실패
    status          TEXT NOT NULL CHECK (status IN ('streaming', 'done', 'stopped', 'error')),
    error           TEXT,
    created_at      TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS attachments (
    id         TEXT PRIMARY KEY,
    message_id INTEGER REFERENCES messages(id) ON DELETE CASCADE,  -- 전송 전에는 NULL
    name       TEXT NOT NULL,
    kind       TEXT NOT NULL CHECK (kind IN ('document', 'image')),
    mime       TEXT NOT NULL,
    size       INTEGER NOT NULL,
    text       TEXT NOT NULL DEFAULT '',  -- 문서: OpenDocKit 이 만든 Markdown
    data       BLOB,                      -- 이미지: 모델에 보낼 바이트
    warning    TEXT,
    created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_messages_conversation ON messages(conversation_id, id);
CREATE INDEX IF NOT EXISTS idx_attachments_message ON attachments(message_id);
CREATE INDEX IF NOT EXISTS idx_conversations_updated ON conversations(updated_at DESC);
"""

# 화면에 보내는 첨부 정보 (본문과 바이트는 무거우므로 뺀다)
_ATTACHMENT_FIELDS = "id, message_id, name, kind, mime, size, length(text) AS chars, warning"


def now() -> str:
    return datetime.now(UTC).isoformat(timespec="milliseconds")


class Database:
    """연결 하나를 공유한다. 쓰기 묶음은 `_tx` 의 잠금으로 서로 섞이지 않게 한다."""

    def __init__(self, conn: aiosqlite.Connection) -> None:
        self._conn = conn
        self._lock = asyncio.Lock()

    @classmethod
    async def open(cls, path: Path) -> "Database":
        path.parent.mkdir(parents=True, exist_ok=True)
        conn = await aiosqlite.connect(path)
        conn.row_factory = aiosqlite.Row
        await conn.execute("PRAGMA foreign_keys = ON")
        await conn.execute("PRAGMA journal_mode = WAL")
        await conn.executescript(SCHEMA)
        db = cls(conn)
        await db._recover()
        return db

    async def close(self) -> None:
        await self._conn.close()

    @asynccontextmanager
    async def _tx(self):
        async with self._lock:
            try:
                yield self._conn
                await self._conn.commit()
            except BaseException:
                await self._conn.rollback()
                raise

    async def _all(self, sql: str, args: tuple = ()) -> list[dict[str, Any]]:
        async with self._conn.execute(sql, args) as cursor:
            return [dict(row) for row in await cursor.fetchall()]

    async def _one(self, sql: str, args: tuple = ()) -> dict[str, Any] | None:
        async with self._conn.execute(sql, args) as cursor:
            row = await cursor.fetchone()
            return dict(row) if row else None

    async def _recover(self) -> None:
        """지난번 서버가 생성 도중 꺼졌거나, 올리기만 하고 보내지 않은 파일이 남은 경우를 정리한다."""
        yesterday = (datetime.now(UTC) - timedelta(days=1)).isoformat(timespec="milliseconds")
        async with self._tx() as conn:
            await conn.execute("UPDATE messages SET status = CASE WHEN content = '' THEN 'stopped' ELSE 'done' END "
                               "WHERE status = 'streaming'")
            await conn.execute("DELETE FROM attachments WHERE message_id IS NULL AND created_at < ?", (yesterday,))

    # ---- 대화 ----

    async def list_conversations(self, query: str = "") -> list[dict[str, Any]]:
        if not query:
            return await self._all("SELECT * FROM conversations ORDER BY updated_at DESC")
        escaped = query.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
        like = f"%{escaped}%"
        return await self._all(
            r"""SELECT * FROM conversations c
                WHERE c.title LIKE ? ESCAPE '\' OR EXISTS (
                    SELECT 1 FROM messages m WHERE m.conversation_id = c.id AND m.content LIKE ? ESCAPE '\')
                ORDER BY c.updated_at DESC""", (like, like))

    async def get_conversation(self, conversation_id: str) -> dict[str, Any] | None:
        return await self._one("SELECT * FROM conversations WHERE id = ?", (conversation_id,))

    async def rename_conversation(self, conversation_id: str, title: str, *, only_if: str | None = None) -> bool:
        """`only_if`: 현재 제목이 이 값일 때만 바꾼다 (자동 제목이 사용자가 고친 제목을 덮지 않게)."""
        async with self._tx() as conn:
            cursor = await conn.execute("UPDATE conversations SET title = ? WHERE id = ? AND title = coalesce(?, title)",
                                        (title, conversation_id, only_if))
            return cursor.rowcount > 0

    async def delete_conversation(self, conversation_id: str) -> bool:
        async with self._tx() as conn:
            cursor = await conn.execute("DELETE FROM conversations WHERE id = ?", (conversation_id,))
            return cursor.rowcount > 0

    # ---- 메시지 ----

    async def list_messages(self, conversation_id: str) -> list[dict[str, Any]]:
        messages = await self._all("SELECT * FROM messages WHERE conversation_id = ? ORDER BY id", (conversation_id,))
        attachments = await self._all(
            f"""SELECT {_ATTACHMENT_FIELDS} FROM attachments
                WHERE message_id IN (SELECT id FROM messages WHERE conversation_id = ?) ORDER BY rowid""",
            (conversation_id,))
        by_message = {message["id"]: message for message in messages}
        for message in messages:
            message["attachments"] = []
        for attachment in attachments:
            by_message[attachment["message_id"]]["attachments"].append(attachment)
        return messages

    async def add_turn(self, conversation_id: str | None, title: str, content: str,
                       attachment_ids: list[str]) -> tuple[str, int]:
        """사용자 메시지와 비어 있는 답변을 한 번에 만든다. (대화 id, 답변 id)를 돌려준다."""
        stamp = now()
        async with self._tx() as conn:
            if conversation_id is None:
                conversation_id = str(uuid.uuid4())
                await conn.execute("INSERT INTO conversations VALUES (?, ?, ?, ?)", (conversation_id, title, stamp, stamp))
            else:
                await conn.execute("UPDATE conversations SET updated_at = ? WHERE id = ?", (stamp, conversation_id))
            insert = ("INSERT INTO messages (conversation_id, role, content, status, created_at) "
                      "VALUES (?, ?, ?, ?, ?)")
            user = await conn.execute(insert, (conversation_id, "user", content, "done", stamp))
            for attachment_id in attachment_ids:
                cursor = await conn.execute("UPDATE attachments SET message_id = ? WHERE id = ? AND message_id IS NULL",
                                            (user.lastrowid, attachment_id))
                if cursor.rowcount == 0:
                    raise LookupError(attachment_id)
            answer = await conn.execute(insert, (conversation_id, "assistant", "", "streaming", stamp))
            return conversation_id, answer.lastrowid

    async def mark_streaming(self, message_id: int) -> None:
        """다시 생성: 새 답이 완성될 때까지 이전 답(content)은 남겨 둔다."""
        async with self._tx() as conn:
            await conn.execute("UPDATE messages SET status = 'streaming' WHERE id = ?", (message_id,))

    async def finish_message(self, message_id: int, content: str, status: str, error: str | None) -> dict[str, Any] | None:
        """답변을 저장한다. 새 내용이 없는데 이전 답이 있으면 이전 답을 되살린다."""
        async with self._tx() as conn:
            if content:
                await conn.execute("UPDATE messages SET content = ?, status = ?, error = ? WHERE id = ?",
                                   (content, status, error, message_id))
            else:
                await conn.execute("UPDATE messages SET status = CASE WHEN content = '' THEN ? ELSE 'done' END, "
                                   "error = CASE WHEN content = '' THEN ? ELSE NULL END WHERE id = ?",
                                   (status, error, message_id))
        return await self._one("SELECT * FROM messages WHERE id = ?", (message_id,))

    # ---- 첨부파일 ----

    async def add_attachment(self, *, name: str, kind: str, mime: str, size: int, text: str = "",
                             data: bytes | None = None, warning: str | None = None) -> dict[str, Any]:
        attachment_id = str(uuid.uuid4())
        async with self._tx() as conn:
            await conn.execute("INSERT INTO attachments (id, name, kind, mime, size, text, data, warning, created_at) "
                               "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                               (attachment_id, name, kind, mime, size, text, data, warning, now()))
        row = await self._one(f"SELECT {_ATTACHMENT_FIELDS} FROM attachments WHERE id = ?", (attachment_id,))
        assert row is not None
        return row

    async def get_attachment(self, attachment_id: str) -> dict[str, Any] | None:
        return await self._one("SELECT * FROM attachments WHERE id = ?", (attachment_id,))

    async def delete_pending_attachment(self, attachment_id: str) -> None:
        async with self._tx() as conn:
            await conn.execute("DELETE FROM attachments WHERE id = ? AND message_id IS NULL", (attachment_id,))
