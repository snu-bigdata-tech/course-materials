import sqlite3
import time

from conftest import Chat, chunk
from fastapi.testclient import TestClient
from google.genai import errors

from app.config import Settings, load_settings
from app.main import create_app


def texts(request):
    return [(c.role, [p.text for p in c.parts]) for c in request.contents]


def test_answer_is_saved_and_history_is_sent(chat, gemini):
    first = chat.send("안녕").json()
    messages = chat.wait(first["id"])
    assert [(m["role"], m["content"], m["status"]) for m in messages] == [
        ("user", "안녕", "done"), ("assistant", "안녕하세요!", "done")]
    chat.send("내 이름은?", first["id"])
    chat.wait(first["id"])
    assert texts(gemini.requests[-1]) == [("user", ["안녕"]), ("model", ["안녕하세요!"]), ("user", ["내 이름은?"])]
    assert gemini.requests[-1].model == "gemini-3.5-flash-lite"


def test_stream_events(chat, gemini):
    gemini.hang = True
    cid = chat.send().json()["id"]
    time.sleep(0.1)
    # TestClient 는 응답이 끝나야 돌려주므로, 받는 동안 다른 스레드에서 멈춘다
    from threading import Timer
    Timer(0.2, lambda: chat.client.post(f"/api/conversations/{cid}/stop")).start()
    events = chat.events(cid)
    assert events[0] == ("snapshot", {"message_id": events[0][1]["message_id"], "text": "안녕하세요!"})
    done = next(data for name, data in events if name == "done")
    assert (done["message"]["content"], done["message"]["status"]) == ("안녕하세요!", "stopped")
    assert events[-1][0] == "end"


def test_stream_after_finish_only_ends(chat):
    cid = chat.send().json()["id"]
    chat.wait(cid)
    assert chat.events(cid) == [("end", {})]


def test_busy_conversation_rejects_new_message(chat, gemini):
    gemini.hang = True
    cid = chat.send().json()["id"]
    assert chat.send("또", cid).status_code == 409
    assert chat.client.post(f"/api/conversations/{cid}/regenerate", json={}).status_code == 409
    assert chat.client.post(f"/api/conversations/{cid}/stop").status_code == 204
    assert len(chat.messages(cid)) == 2


def test_thoughts_are_hidden_and_think_level_is_sent(chat, gemini):
    gemini.answer = [chunk("속으로 하는 생각", thought=True), chunk("답", finish="STOP")]
    cid = chat.send(think=True).json()["id"]
    assert chat.wait(cid)[-1]["content"] == "답"
    assert gemini.requests[-1].config.thinking_config.thinking_level.name == "HIGH"


def test_error_keeps_partial_answer_and_can_retry(chat, gemini):
    gemini.answer = [chunk("반쯤"), errors.ClientError(429, {"error": {"message": "quota", "status": "RESOURCE_EXHAUSTED"}})]
    cid = chat.send().json()["id"]
    last = chat.wait(cid)[-1]
    assert (last["content"], last["status"]) == ("반쯤", "error") and "한도" in last["error"]

    gemini.answer = [chunk("완성", finish="STOP")]
    chat.client.post(f"/api/conversations/{cid}/regenerate", json={})
    last = chat.wait(cid)[-1]
    assert (last["content"], last["status"], last["error"]) == ("완성", "done", None)
    assert texts(gemini.requests[-1]) == [("user", ["안녕"])]  # 이전 답은 보내지 않는다


def test_failed_regeneration_keeps_previous_answer(chat, gemini):
    cid = chat.send().json()["id"]
    chat.wait(cid)
    gemini.answer = [errors.ServerError(503, {"error": {"message": "overloaded"}})]
    chat.client.post(f"/api/conversations/{cid}/regenerate", json={})
    last = chat.wait(cid)[-1]
    assert (last["content"], last["status"]) == ("안녕하세요!", "done")


def test_truncated_and_blocked_answers_are_reported(chat, gemini):
    gemini.answer = [chunk("긴 답", finish="MAX_TOKENS")]
    assert "최대 길이" in chat.wait(chat.send().json()["id"])[-1]["error"]
    gemini.answer = []
    assert "빈 답변" in chat.wait(chat.send().json()["id"])[-1]["error"]


def _title(chat, cid, expected):
    for _ in range(100):
        title = chat.client.get(f"/api/conversations/{cid}").json()["title"]
        if title == expected:
            return title
        time.sleep(0.02)
    return title


def test_title_rename_search_delete(chat):
    cid = chat.send("첫 메시지 100%").json()["id"]
    chat.wait(cid)
    assert _title(chat, cid, "인사 나누기") == "인사 나누기"
    assert chat.client.patch(f"/api/conversations/{cid}", json={"title": " 새 이름 "}).json() == {"title": "새 이름"}
    assert chat.client.patch(f"/api/conversations/{cid}", json={"title": "  "}).status_code == 422
    search = lambda q: len(chat.client.get("/api/conversations", params={"q": q}).json())  # noqa: E731
    assert (search("새 이"), search("100%"), search("1%0"), search("없음")) == (1, 1, 0, 0)
    assert chat.client.delete(f"/api/conversations/{cid}").status_code == 204
    assert chat.client.get(f"/api/conversations/{cid}").status_code == 404
    assert chat.client.get("/api/conversations").json() == []


def test_deleting_while_answering(chat, gemini):
    gemini.hang = True
    cid = chat.send().json()["id"]
    assert chat.client.delete(f"/api/conversations/{cid}").status_code == 204


def test_history_survives_restart_and_interrupted_answer_is_recovered(settings, gemini):
    with TestClient(create_app(settings, gemini), base_url="http://localhost") as client:
        chat = Chat(client)
        cid = chat.send().json()["id"]
        chat.wait(cid)
    with sqlite3.connect(settings.database_path) as conn:  # 서버가 갑자기 꺼진 상황
        conn.execute("UPDATE messages SET status = 'streaming', content = '' WHERE role = 'assistant'")
    with TestClient(create_app(settings, gemini), base_url="http://localhost") as client:
        assert [m["status"] for m in Chat(client).messages(cid)] == ["done", "stopped"]


def test_old_turns_are_dropped_over_the_limit(tmp_path, gemini):
    settings = Settings(gemini_api_key="test", database_path=tmp_path / "a.sqlite3", max_context_chars=30)
    with TestClient(create_app(settings, gemini), base_url="http://localhost") as client:
        chat = Chat(client)
        cid = chat.send("가" * 20).json()["id"]
        chat.wait(cid)
        chat.send("나" * 20, cid)
        chat.wait(cid)
        assert texts(gemini.requests[-1]) == [("user", ["나" * 20])]
        assert chat.send("다" * 31, cid).status_code == 422


def test_missing_key(tmp_path):
    settings = Settings(gemini_api_key="", database_path=tmp_path / "a.sqlite3")
    with TestClient(create_app(settings), base_url="http://localhost") as client:
        assert client.get("/api/config").json()["ready"] is False
        response = Chat(client).send()
        assert response.status_code == 503 and "GEMINI_API_KEY" in response.json()["detail"]
        assert client.get("/api/conversations").json() == []


def test_key_comes_from_the_environment(monkeypatch):
    monkeypatch.setenv("GEMINI_API_KEY", " secret-value ")
    settings = load_settings()
    assert settings.gemini_api_key == "secret-value"
    assert "secret-value" not in repr(settings)


def test_empty_message_and_unknown_conversation(chat):
    assert chat.send("   ").status_code == 422
    assert chat.send("안녕", "없는-대화").status_code == 404


def test_pages_and_security(client):
    for path in ("/", "/c/abc"):
        response = client.get(path)
        assert response.status_code == 200 and "img-src 'self'" in response.headers["content-security-policy"]
    assert client.get("/", headers={"host": "evil.example"}).status_code == 400
