"""환경변수 설정. 모든 값은 .env 또는 셸 환경변수에서 읽는다."""

import os
from dataclasses import dataclass, field
from pathlib import Path

from dotenv import load_dotenv

BASE_DIR = Path(__file__).resolve().parent.parent
STATIC_DIR = BASE_DIR / "static"


def _bool(name: str, default: bool) -> bool:
    value = os.getenv(name, "").strip().lower()
    return default if not value else value in {"1", "true", "yes", "on"}


def _int(name: str, default: int) -> int:
    value = os.getenv(name, "").strip()
    return int(value) if value else default


@dataclass(frozen=True)
class Settings:
    gemini_api_key: str = field(default="", repr=False)  # 로그에 찍히지 않게 repr 에서 뺀다
    gemini_model: str = "gemini-3.5-flash-lite"
    host: str = "127.0.0.1"
    port: int = 8000
    allowed_hosts: tuple[str, ...] = ("localhost", "127.0.0.1")
    database_path: Path = BASE_DIR / "data" / "chatbot.sqlite3"
    max_upload_bytes: int = 30 * 1024 * 1024
    max_document_chars: int = 200_000
    max_context_chars: int = 600_000
    describe_images: bool = True
    max_described_images: int = 20


def load_settings() -> Settings:
    load_dotenv(BASE_DIR / ".env")  # 이미 설정된 환경변수는 덮어쓰지 않는다
    hosts = os.getenv("ALLOWED_HOSTS", "").strip() or "localhost,127.0.0.1"
    return Settings(
        gemini_api_key=os.getenv("GEMINI_API_KEY", "").strip(),
        gemini_model=os.getenv("GEMINI_MODEL", "").strip() or "gemini-3.5-flash-lite",
        host=os.getenv("HOST", "").strip() or "127.0.0.1",
        port=_int("PORT", 8000),
        allowed_hosts=tuple(h.strip() for h in hosts.split(",") if h.strip()),
        # 상대 경로는 프로젝트 폴더 기준 (절대 경로면 그대로 쓰인다)
        database_path=BASE_DIR / (os.getenv("DATABASE_PATH", "").strip() or "data/chatbot.sqlite3"),
        max_upload_bytes=_int("MAX_UPLOAD_MB", 30) * 1024 * 1024,
        max_document_chars=_int("MAX_DOCUMENT_CHARS", 200_000),
        max_context_chars=_int("MAX_CONTEXT_CHARS", 600_000),
        describe_images=_bool("DESCRIBE_IMAGES", True),
        max_described_images=_int("MAX_DESCRIBED_IMAGES", 20),
    )
