"""답변 생성 작업.

생성은 브라우저 연결과 분리된 백그라운드 작업이다. 그래서 새로고침하거나 다른 대화로 옮겨도 답변은 끝까지
만들어져 저장되고, 돌아오면 그 시점까지의 내용(snapshot)부터 이어서 볼 수 있다.
작업 목록은 메모리에 있으므로 서버 프로세스는 하나만 띄워야 한다.
"""

import asyncio
import logging
from collections.abc import AsyncIterator, Iterator
from contextlib import contextmanager
from typing import Any

from google import genai
from google.genai import types

from app import gemini
from app.config import Settings
from app.db import Database

logger = logging.getLogger("chatbot")
Event = tuple[str, dict[str, Any]]


class Busy(Exception):
    """그 대화의 답변을 이미 만들고 있다."""


class Generation:
    def __init__(self, conversation_id: str, message_id: int) -> None:
        self.conversation_id = conversation_id
        self.message_id = message_id
        self.text = ""
        self.task: asyncio.Task[None] | None = None
        self._subscribers: set[asyncio.Queue[Event | None]] = set()
        self._stopping = False

    def publish(self, name: str, data: dict[str, Any]) -> None:
        for queue in self._subscribers:
            queue.put_nowait((name, data))

    def close(self) -> None:
        for queue in self._subscribers:
            queue.put_nowait(None)

    async def events(self) -> AsyncIterator[Event | None]:
        """지금까지의 내용을 먼저 주고 이후 조각을 이어 준다. 오래 조용하면 None(연결 유지 신호)을 준다."""
        queue: asyncio.Queue[Event | None] = asyncio.Queue()
        self._subscribers.add(queue)  # 아래 snapshot 과의 사이에 await 가 없어 빠지거나 겹치는 조각이 없다
        snapshot = {"message_id": self.message_id, "text": self.text}
        try:
            yield "snapshot", snapshot
            while True:
                try:
                    event = await asyncio.wait_for(queue.get(), timeout=15)
                except TimeoutError:
                    yield None
                    continue
                if event is None:
                    return
                yield event
        finally:
            self._subscribers.discard(queue)

    async def stop(self) -> None:
        if self.task and not self.task.done():
            if not self._stopping:  # 두 번 취소하면 저장하는 도중에 끊길 수 있다
                self._stopping = True
                self.task.cancel()
            await asyncio.wait([self.task])


class Generator:
    def __init__(self, db: Database, settings: Settings, client: genai.Client | None) -> None:
        self._db = db
        self._settings = settings
        self._client = client
        self._active: dict[str, Generation] = {}
        self._reserved: set[str] = set()
        self._titles: set[asyncio.Task[None]] = set()  # 제목 짓기와 뒷정리 작업 (참조를 잡아 두어야 중간에 사라지지 않는다)

    @property
    def ready(self) -> bool:
        return self._client is not None

    def get(self, conversation_id: str) -> Generation | None:
        return self._active.get(conversation_id)

    @contextmanager
    def reserve(self, conversation_id: str) -> Iterator[None]:
        """DB 에 저장하고 start 를 부를 때까지 자리를 맡는다. 동시에 온 두 요청이 답변을 둘 만들지 않게 한다."""
        if conversation_id in self._active or conversation_id in self._reserved:
            raise Busy
        self._reserved.add(conversation_id)
        try:
            yield
        finally:
            self._reserved.discard(conversation_id)

    def start(self, conversation_id: str, message_id: int, *, think: bool,
              title_from: str | None = None, provisional_title: str = "",
              title_photo: types.Part | None = None) -> None:
        generation = Generation(conversation_id, message_id)
        self._active[conversation_id] = generation
        title = None
        if title_from:
            title = asyncio.create_task(self._title(generation, title_from, provisional_title, title_photo))
            self._titles.add(title)
            title.add_done_callback(self._titles.discard)
        generation.task = asyncio.create_task(self._run(generation, think))

        async def close_after_title() -> None:
            await asyncio.wait([task for task in (generation.task, title) if task])
            generation.close()

        closer = asyncio.create_task(close_after_title())
        self._titles.add(closer)
        closer.add_done_callback(self._titles.discard)

    async def stop(self, conversation_id: str) -> None:
        if generation := self._active.get(conversation_id):
            await generation.stop()

    async def shutdown(self) -> None:
        for generation in list(self._active.values()):
            await generation.stop()
        for task in list(self._titles):
            task.cancel()
        await asyncio.gather(*self._titles, return_exceptions=True)

    async def _run(self, generation: Generation, think: bool) -> None:
        status, error = "done", None
        try:
            messages = await self._db.list_messages(generation.conversation_id)
            history = [m for m in messages if m["id"] < generation.message_id]
            contents = await gemini.build_contents(self._db, history, self._settings.max_context_chars)
            async for text in gemini.stream_answer(self._client, self._settings.gemini_model, contents, think=think):
                generation.text += text
                generation.publish("delta", {"text": text})
            if not generation.text.strip():
                status, error = "error", "모델이 빈 답변을 보냈습니다. 다시 시도해 주세요."
        except asyncio.CancelledError:
            status = "stopped"
        except Exception as exc:
            if not isinstance(exc, gemini.ModelError):
                logger.exception("답변 생성 실패")
            status, error = "error", gemini.explain(exc)
        try:
            message = await self._db.finish_message(generation.message_id, generation.text, status, error)
            # 다시 생성하다 실패하면 이전 답이 남으므로, 이번 오류는 따로 알려 준다
            generation.publish("done", {"message": message, "error": error})
        finally:
            self._active.pop(generation.conversation_id, None)

    async def _title(self, generation: Generation, first_message: str, provisional: str,
                     photo: types.Part | None) -> None:
        try:
            async with asyncio.timeout(20):
                title = await gemini.make_title(self._client, self._settings.gemini_model, first_message, photo)
            if title and await self._db.rename_conversation(generation.conversation_id, title, only_if=provisional):
                generation.publish("title", {"title": title})
        except Exception as exc:  # 제목은 없어도 된다: 첫 메시지 앞부분이 그대로 제목이 된다
            logger.warning("제목 생성 실패: %s", type(exc).__name__)
