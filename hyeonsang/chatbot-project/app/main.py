"""FastAPI 앱: 화면과 API."""

import json
import unicodedata
from contextlib import asynccontextmanager
from pathlib import PurePath
from typing import Annotated
from urllib.parse import quote

from fastapi import FastAPI, HTTPException, Request, Response, UploadFile
from fastapi.responses import FileResponse, JSONResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles
from google.genai import types
from opendockit import IMAGE_EXTENSIONS, IsolatedConverter
from pydantic import BaseModel, StringConstraints
from starlette.middleware.trustedhost import TrustedHostMiddleware

from app import gemini
from app.config import STATIC_DIR, Settings, load_settings
from app.db import Database
from app.documents import ACCEPTED, DocumentReader, FileError
from app.generation import Busy, Generator

MAX_ATTACHMENTS = 10
MAX_PHOTO_BYTES = 12 * 1024 * 1024  # 메시지 하나에 담는 사진의 합계 (gemini.MAX_INLINE_IMAGE_BYTES 보다 조금 작게)

# 모델이 쓴 답변(첨부 문서의 영향을 받을 수 있다)이 외부 주소로 정보를 내보내지 못하게 막는다
SECURITY_HEADERS = {
    "Content-Security-Policy": "default-src 'self'; style-src 'self' 'unsafe-inline'; img-src 'self' data: blob:; "
                               "object-src 'none'; base-uri 'none'; form-action 'self'; frame-ancestors 'none'",
    "X-Content-Type-Options": "nosniff",
    "Referrer-Policy": "no-referrer",
}


class SecurityHeaders:
    """스트리밍 응답을 건드리지 않도록 순수 ASGI 미들웨어로 헤더만 붙인다."""

    def __init__(self, app) -> None:
        self.app = app

    async def __call__(self, scope, receive, send) -> None:
        async def send_with_headers(message) -> None:
            if message["type"] == "http.response.start":
                headers = [(k.lower().encode(), v.encode()) for k, v in SECURITY_HEADERS.items()]
                if not any(k.lower() == b"cache-control" for k, _ in message["headers"]):
                    headers.append((b"cache-control", b"no-cache"))  # 파일을 고치면 바로 반영되게
                message["headers"] = [*message["headers"], *headers]
            await send(message)

        await self.app(scope, receive, send_with_headers if scope["type"] == "http" else send)


Title = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=100)]


class ChatRequest(BaseModel):
    conversation_id: str | None = None
    content: Annotated[str, StringConstraints(strip_whitespace=True, max_length=100_000)] = ""
    attachment_ids: list[str] = []
    think: bool = False


class RegenerateRequest(BaseModel):
    think: bool = False


class RenameRequest(BaseModel):
    title: Title


def create_app(settings: Settings | None = None, client=None) -> FastAPI:
    """`client`: 테스트에서 가짜 Gemini 클라이언트를 넣을 때 쓴다."""
    settings = settings or load_settings()

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        nonlocal client
        client = client or gemini.create_client(settings)
        db = await Database.open(settings.database_path)
        generator = Generator(db, settings, client)
        try:
            async with IsolatedConverter(workers=2) as converter:
                app.state.db = db
                app.state.generator = generator
                app.state.reader = DocumentReader(converter, settings, client)
                yield
        finally:
            await generator.shutdown()
            await db.close()

    app = FastAPI(title="Chatbot", lifespan=lifespan)
    app.add_middleware(TrustedHostMiddleware, allowed_hosts=list(settings.allowed_hosts))
    app.add_middleware(SecurityHeaders)

    def require_ready() -> None:
        if not app.state.generator.ready:
            raise HTTPException(503, "GEMINI_API_KEY가 설정되지 않았습니다. .env 파일에 키를 넣고 서버를 다시 시작해 주세요.")

    async def require_conversation(conversation_id: str) -> dict:
        conversation = await app.state.db.get_conversation(conversation_id)
        if conversation is None:
            raise HTTPException(404, "대화를 찾을 수 없습니다.")
        return conversation

    @app.exception_handler(Busy)
    async def busy(request: Request, exc: Busy):
        return JSONResponse({"detail": "아직 답변을 만들고 있습니다."}, 409)

    # ---- 설정 ----

    @app.get("/api/config")
    async def config():
        return {"ready": app.state.generator.ready, "model": settings.gemini_model, "accept": ACCEPTED,
                "accept_images": sorted(IMAGE_EXTENSIONS),
                "max_upload_bytes": settings.max_upload_bytes, "max_attachments": MAX_ATTACHMENTS}

    # ---- 대화 ----

    @app.get("/api/conversations")
    async def list_conversations(q: str = ""):
        return await app.state.db.list_conversations(q.strip())

    @app.get("/api/conversations/{conversation_id}")
    async def get_conversation(conversation_id: str):
        conversation = await require_conversation(conversation_id)
        return {**conversation, "messages": await app.state.db.list_messages(conversation_id)}

    @app.patch("/api/conversations/{conversation_id}")
    async def rename_conversation(conversation_id: str, body: RenameRequest):
        if not await app.state.db.rename_conversation(conversation_id, body.title):
            raise HTTPException(404, "대화를 찾을 수 없습니다.")
        return {"title": body.title}

    @app.delete("/api/conversations/{conversation_id}", status_code=204)
    async def delete_conversation(conversation_id: str):
        await app.state.generator.stop(conversation_id)
        if not await app.state.db.delete_conversation(conversation_id):
            raise HTTPException(404, "대화를 찾을 수 없습니다.")

    # ---- 채팅 ----

    @app.post("/api/chat", status_code=201)
    async def chat(body: ChatRequest):
        """메시지를 저장하고 답변 생성을 시작한다. 답변은 /stream 으로 받는다."""
        require_ready()
        db: Database = app.state.db
        ids = list(dict.fromkeys(body.attachment_ids))
        if not body.content and not ids:
            raise HTTPException(422, "메시지를 입력해 주세요.")
        if len(ids) > MAX_ATTACHMENTS:
            raise HTTPException(422, f"파일은 한 번에 {MAX_ATTACHMENTS}개까지 보낼 수 있습니다.")
        files = [await db.get_attachment(i) for i in ids]
        if any(f is None or f["message_id"] is not None for f in files):
            raise HTTPException(422, "첨부파일을 찾을 수 없습니다. 다시 올려 주세요.")
        total = len(body.content) + sum(len(f["text"]) for f in files)
        if total > settings.max_context_chars:
            raise HTTPException(422, f"첨부 문서가 너무 깁니다. (합계 {total:,}자, 최대 {settings.max_context_chars:,}자)")

        photos = [f for f in files if f["kind"] == "image"]
        if sum(len(f["data"]) for f in photos) > MAX_PHOTO_BYTES:
            raise HTTPException(422, "사진의 용량 합계가 너무 큽니다. 몇 장을 빼고 나누어 보내 주세요.")

        names = ", ".join(f["name"] for f in files)
        only_photos = not body.content and len(photos) == len(files)
        provisional = "사진" if only_photos else " ".join((body.content or names).split())[:40]
        # 글 없이 사진만 보내면 파일 이름만으로는 제목을 지을 수 없어 사진을 함께 준다
        title_photo = (types.Part.from_bytes(data=photos[0]["data"], mime_type=photos[0]["mime"])
                       if photos and not body.content else None)
        title_from = f"{body.content}\n첨부파일: {names}" if names else body.content
        if only_photos:
            title_from = "(글 없이 사진만 보냈습니다)"  # 파일 이름을 주면 그것을 제목으로 삼는다
        try:
            if body.conversation_id is None:
                conversation_id, message_id = await db.add_turn(None, provisional, body.content, ids)
                app.state.generator.start(conversation_id, message_id, think=body.think,
                                          title_from=title_from, provisional_title=provisional, title_photo=title_photo)
            else:
                conversation_id = body.conversation_id
                await require_conversation(conversation_id)
                with app.state.generator.reserve(conversation_id):
                    _, message_id = await db.add_turn(conversation_id, provisional, body.content, ids)
                    app.state.generator.start(conversation_id, message_id, think=body.think)
        except LookupError as exc:  # 확인한 뒤 저장하기 전에 다른 요청이 그 파일을 먼저 쓴 경우
            raise HTTPException(409, "첨부파일이 이미 사용되었습니다. 다시 올려 주세요.") from exc
        return await get_conversation(conversation_id)

    @app.post("/api/conversations/{conversation_id}/regenerate")
    async def regenerate(conversation_id: str, body: RegenerateRequest):
        require_ready()
        await require_conversation(conversation_id)
        with app.state.generator.reserve(conversation_id):
            messages = await app.state.db.list_messages(conversation_id)
            if not messages or messages[-1]["role"] != "assistant":
                raise HTTPException(409, "다시 만들 답변이 없습니다.")
            message_id = messages[-1]["id"]
            await app.state.db.mark_streaming(message_id)
            app.state.generator.start(conversation_id, message_id, think=body.think)
        return {"message_id": message_id}

    @app.post("/api/conversations/{conversation_id}/stop", status_code=204)
    async def stop(conversation_id: str):
        await app.state.generator.stop(conversation_id)

    @app.get("/api/conversations/{conversation_id}/stream")
    async def stream(conversation_id: str):
        """진행 중인 답변을 SSE 로 보낸다: snapshot → delta… → done → (title) → end"""
        await require_conversation(conversation_id)
        generation = app.state.generator.get(conversation_id)

        async def body():
            if generation:
                async for event in generation.events():
                    yield ": keep-alive\n\n" if event is None else _sse(*event)
            yield _sse("end", {})

        return StreamingResponse(body(), media_type="text/event-stream",
                                 headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"})

    # ---- 파일 ----

    @app.post("/api/files", status_code=201)
    async def upload(file: UploadFile):
        limit = settings.max_upload_bytes
        if (file.size or 0) > limit:
            raise HTTPException(413, f"파일은 {limit // 1024 // 1024}MB까지 올릴 수 있습니다.")
        name = _clean_name(file.filename)
        data = await file.read()
        try:
            prepared = await app.state.reader.prepare(data, name)
        except FileError as exc:
            raise HTTPException(422, str(exc)) from exc
        return await app.state.db.add_attachment(
            name=name, kind=prepared.kind, mime=prepared.mime, size=len(data),
            text=prepared.text, data=prepared.data, warning=prepared.warning)

    @app.get("/api/files/{attachment_id}")
    async def get_file(attachment_id: str):
        """이미지는 그대로, 문서는 변환된 Markdown 으로 돌려준다."""
        attachment = await app.state.db.get_attachment(attachment_id)
        if attachment is None:
            raise HTTPException(404, "파일을 찾을 수 없습니다.")
        headers = {"Cache-Control": "private, max-age=31536000, immutable"}
        if attachment["kind"] == "image":
            return Response(attachment["data"], media_type=attachment["mime"], headers=headers)
        headers["Content-Disposition"] = f"inline; filename*=UTF-8''{quote(attachment['name'])}.md"
        return Response(attachment["text"], media_type="text/plain; charset=utf-8", headers=headers)

    @app.delete("/api/files/{attachment_id}", status_code=204)
    async def delete_file(attachment_id: str):
        """보내기 전에 첨부를 취소할 때. 이미 보낸 파일은 지우지 않는다."""
        await app.state.db.delete_pending_attachment(attachment_id)

    # ---- 화면 ----

    @app.get("/")
    @app.get("/c/{conversation_id}")
    async def index(conversation_id: str = ""):
        return FileResponse(STATIC_DIR / "index.html")

    app.mount("/static", StaticFiles(directory=STATIC_DIR), name="static")
    return app


def _sse(name: str, data: dict) -> str:
    return f"event: {name}\ndata: {json.dumps(data, ensure_ascii=False)}\n\n"


def _clean_name(filename: str | None) -> str:
    # macOS 는 한글 파일명을 자모가 풀린 형태로 보내기도 해서 NFC 로 합친다
    name = PurePath((filename or "").replace("\\", "/")).name
    name = "".join(c for c in unicodedata.normalize("NFC", name) if c.isprintable())
    return name[-200:] or "file"
