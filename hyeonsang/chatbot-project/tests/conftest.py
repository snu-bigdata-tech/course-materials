import asyncio
import json
import time
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient
from google.genai import types

from app.config import Settings
from app.main import create_app


def chunk(text="", *, thought=False, finish=None):
    part = types.Part(text=text, thought=thought or None)
    return types.GenerateContentResponse(candidates=[
        types.Candidate(content=types.Content(role="model", parts=[part]), finish_reason=finish)])


class FakeGemini:
    """google.genai.Client 대신 쓰는 가짜. `answer` 를 바꿔 여러 상황을 만든다."""

    def __init__(self):
        self.requests = []
        self.answer = [chunk("안녕"), chunk("하세요!", finish="STOP")]  # 예외를 넣으면 그 자리에서 던진다
        self.hang = False  # 조각을 다 보낸 뒤 끝나지 않는다 (중지 테스트)
        self.title = "인사 나누기"
        self.aio = SimpleNamespace(models=self)

    async def generate_content_stream(self, *, model, contents, config):
        self.requests.append(SimpleNamespace(model=model, contents=contents, config=config))
        return self._stream(list(self.answer))

    async def _stream(self, answer):
        for item in answer:
            if isinstance(item, Exception):
                raise item
            yield item
        if self.hang:
            await asyncio.Event().wait()

    async def generate_content(self, *, model, contents, config=None):
        text = self.title if isinstance(contents, str) else "매출 막대그래프: 1분기 100, 2분기 150"
        return types.GenerateContentResponse(candidates=[
            types.Candidate(content=types.Content(role="model", parts=[types.Part(text=text)]), finish_reason="STOP")])


@pytest.fixture
def gemini():
    return FakeGemini()


@pytest.fixture
def settings(tmp_path):
    return Settings(gemini_api_key="test", database_path=tmp_path / "test.sqlite3")


@pytest.fixture
def client(settings, gemini):
    with TestClient(create_app(settings, gemini), base_url="http://localhost") as test_client:
        yield test_client


class Chat:
    def __init__(self, client):
        self.client = client

    def send(self, content="안녕", conversation_id=None, **extra):
        return self.client.post("/api/chat", json={"content": content, "conversation_id": conversation_id, **extra})

    def events(self, conversation_id):
        body = self.client.get(f"/api/conversations/{conversation_id}/stream").text
        blocks = [b for b in body.split("\n\n") if b.startswith("event:")]
        return [(b.split("\n")[0][7:], json.loads(b.split("\n")[1][6:])) for b in blocks]

    def messages(self, conversation_id):
        return self.client.get(f"/api/conversations/{conversation_id}").json()["messages"]

    def wait(self, conversation_id):
        """답변이 끝날 때까지 기다렸다가 메시지 목록을 돌려준다."""
        for _ in range(200):
            messages = self.messages(conversation_id)
            if messages[-1]["status"] != "streaming":
                return messages
            time.sleep(0.02)
        raise AssertionError("답변이 끝나지 않았습니다")

    def upload(self, name, data):
        return self.client.post("/api/files", files={"file": (name, data)})


@pytest.fixture
def chat(client):
    return Chat(client)
