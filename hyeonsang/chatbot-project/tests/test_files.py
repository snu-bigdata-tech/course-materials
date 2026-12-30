import io
import unicodedata

from conftest import Chat
from docx import Document
from fastapi.testclient import TestClient
from openpyxl import Workbook
from PIL import Image

from app.config import Settings
from app.main import create_app


def docx(*paragraphs, picture=None):
    document = Document()
    for paragraph in paragraphs:
        document.add_paragraph(paragraph)
    if picture:
        document.add_picture(io.BytesIO(picture))
    out = io.BytesIO()
    document.save(out)
    return out.getvalue()


def picture(size=(300, 200), kind="PNG", color="red", mode="RGB"):
    out = io.BytesIO()
    Image.new(mode, size, color).save(out, kind)
    return out.getvalue()


def test_document_is_converted_and_sent_with_every_turn(chat, gemini):
    file = chat.upload("보고서.docx", docx("매출은 42억 원이다")).json()
    assert (file["kind"], file["name"], file["warning"]) == ("document", "보고서.docx", None)
    cid = chat.send("요약해 줘", attachment_ids=[file["id"]]).json()["id"]
    assert chat.wait(cid)[0]["attachments"][0]["name"] == "보고서.docx"
    chat.send("더 자세히", cid)
    chat.wait(cid)
    first = gemini.requests[-1].contents[0].parts
    assert first[0].text.startswith('<document name="보고서.docx">') and "매출은 42억 원이다" in first[0].text
    assert first[1].text == "요약해 줘"
    # 한 번 보낸 파일은 다른 메시지에 다시 붙일 수 없다
    assert chat.send("또", attachment_ids=[file["id"]]).status_code == 422


def test_spreadsheet(chat):
    book = Workbook()
    book.active.append(["지역", "매출"])
    book.active.append(["서울", 1234])
    out = io.BytesIO()
    book.save(out)
    file = chat.upload("표.xlsx", out.getvalue()).json()
    assert "| 서울 | 1234 |" in chat.client.get(f"/api/files/{file['id']}").text


def test_pictures_in_documents_are_described(chat):
    noise = Image.effect_noise((400, 300), 80).convert("RGB")
    out = io.BytesIO()
    noise.save(out, "PNG")
    file = chat.upload("그림.docx", docx("분기 실적", picture=out.getvalue())).json()
    assert "1분기 100" in chat.client.get(f"/api/files/{file['id']}").text


def test_image_is_shrunk_and_sent_as_bytes(chat, gemini):
    file = chat.upload("사진.png", picture((5000, 1000))).json()
    assert (file["kind"], file["mime"]) == ("image", "image/jpeg")
    saved = chat.client.get(f"/api/files/{file['id']}").content
    assert Image.open(io.BytesIO(saved)).size == (2048, 410)
    cid = chat.send("", attachment_ids=[file["id"]]).json()["id"]  # 글 없이 이미지만
    chat.wait(cid)
    assert gemini.requests[-1].contents[0].parts[0].inline_data.data == saved


def test_transparent_image_stays_png(chat):
    data = picture(mode="RGBA", color=(255, 0, 0, 100))
    assert chat.upload("a.png", data).json()["mime"] == "image/png"


def test_refused_files(chat):
    for name, data in {"a.exe": b"MZ", "a.heic": b"x", "a.png": b"not an image", "a.docx": b"", "b.pdf": b"%PDF-broken"}.items():
        response = chat.upload(name, data)
        assert response.status_code == 422, name
        assert isinstance(response.json()["detail"], str)


def test_limits(tmp_path, gemini):
    settings = Settings(gemini_api_key="test", database_path=tmp_path / "a.sqlite3", max_upload_bytes=50_000, max_document_chars=1000)
    with TestClient(create_app(settings, gemini), base_url="http://localhost") as client:
        chat = Chat(client)
        assert chat.upload("a.txt", b"a" * 50_001).status_code == 413
        file = chat.upload("a.txt", "안녕하세요 여러분\n\n".encode() * 500).json()
        assert file["chars"] <= 1000 and "앞부분만" in file["warning"]


def test_cancelling_an_attachment(chat):
    pending = chat.upload("a.txt", b"hello").json()["id"]
    chat.client.delete(f"/api/files/{pending}")
    assert chat.client.get(f"/api/files/{pending}").status_code == 404

    sent = chat.upload("b.txt", b"hello").json()["id"]
    cid = chat.send("읽어 줘", attachment_ids=[sent]).json()["id"]
    chat.wait(cid)
    chat.client.delete(f"/api/files/{sent}")
    assert chat.client.get(f"/api/files/{sent}").status_code == 200  # 보낸 파일은 남는다
    chat.client.delete(f"/api/conversations/{cid}")
    assert chat.client.get(f"/api/files/{sent}").status_code == 404  # 대화를 지우면 함께 지워진다


def test_mac_file_names_are_normalized(chat):
    name = chat.upload(unicodedata.normalize("NFD", "한글 문서.txt"), b"hi").json()["name"]
    assert name == "한글 문서.txt"
