"""실행: uv run python -m app"""

import uvicorn

from app.config import load_settings
from app.main import create_app

if __name__ == "__main__":
    settings = load_settings()
    if not settings.gemini_api_key:
        print("※ GEMINI_API_KEY가 없습니다. .env.example을 .env로 복사해 키를 넣어 주세요. (화면은 열리지만 답변은 할 수 없습니다)")
    uvicorn.run(create_app(settings), host=settings.host, port=settings.port, timeout_graceful_shutdown=3)
