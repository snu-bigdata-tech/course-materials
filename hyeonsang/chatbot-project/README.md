# Chatbot

Gemini로 답하는 ChatGPT 스타일 챗봇입니다. 대화가 저장되고, 문서와 이미지를 첨부해 질문할 수 있습니다.

| 구분 | 사용 기술 |
| --- | --- |
| 백엔드 | FastAPI |
| AI | `gemini-3.5-flash-lite` (`google-genai` SDK) |
| 파일 변환 | [OpenDocKit](https://github.com/hyeonsang010716/OpenDocKit) |
| DB | SQLite |
| 화면 | HTML · CSS · JavaScript (빌드 과정 없음) |

## 실행

[uv](https://docs.astral.sh/uv/)가 필요합니다.

```bash
cp .env.example .env      # .env 를 열어 GEMINI_API_KEY 를 채웁니다
uv run python -m app      # 처음 실행할 때 필요한 패키지를 설치합니다
```

<http://127.0.0.1:8000> 을 엽니다. API 키는 <https://aistudio.google.com/apikey> 에서 발급합니다.

`.env` 대신 `export GEMINI_API_KEY=...` 로 넣어도 되고, 둘 다 있으면 셸 환경변수가 우선합니다.
키는 서버에서만 쓰이며 브라우저로 보내지 않습니다. 다른 설정은 `.env.example` 에 있습니다.

## 기능

- 대화 저장, 이름 바꾸기, 삭제, 제목·내용 검색, 첫 메시지로 제목 자동 생성
- 실시간 답변, 중지, 다시 생성. 새로고침하거나 다른 대화로 옮겨도 답변은 끝까지 만들어집니다.
- **Think**: 켜면 모델이 더 오래 생각하고 답합니다 (`thinking_level` high, 끄면 minimal).
- 파일 첨부(버튼, 끌어다 놓기, 이미지 붙여넣기)
  - 문서(PDF, HWP/HWPX, DOCX, PPTX, XLSX, CSV, 코드 등)는 OpenDocKit이 Markdown으로 바꿉니다. 보낸 문서 카드를 누르면 변환 결과를 볼 수 있습니다.
  - 사진(JPG, PNG, WebP, HEIC 등)은 AI가 직접 봅니다. 회전을 바로잡고 크기를 줄여 인코딩하며, 긴 화면 캡처는 글자가 읽히도록 나누어 보냅니다. 촬영 위치 같은 메타데이터는 저장하지도 보내지도 않습니다.
- 코드 강조, 표, LaTeX 수식, 어두운 화면, 모바일 화면

## 알아 둘 점

- 첨부한 내용과 대화는 답변을 위해 Google Gemini API로 전송됩니다. 문서 속 그림과 스캔 페이지도 읽기 위해 전송되며(문서당 최대 20장), `DESCRIBE_IMAGES=false` 로 끌 수 있습니다.
- 이전 대화와 첨부한 문서·사진은 질문할 때마다 다시 보내므로, 긴 문서가 있는 대화는 토큰을 많이 씁니다.
- 로그인 기능이 없습니다. 기본값처럼 내 컴퓨터(127.0.0.1)에서만 쓰세요. 외부에 공개하려면 인증이 먼저 필요합니다.
- 진행 중인 답변을 메모리에서 관리하므로 서버 프로세스는 하나만 실행하세요.
- 모든 대화는 `data/chatbot.sqlite3` 에 있습니다. 백업할 때는 서버를 끄고 `data/` 폴더를 복사하세요.
- HEIC를 읽는 `pillow-heif`에는 GPL/LGPL 코덱이 들어 있습니다. 이 앱을 묶어서 배포할 때는 라이선스를 확인하세요.

## 구조

```
app/
  __main__.py     실행
  config.py       환경변수
  main.py         API 와 화면 제공
  generation.py   답변 생성 작업과 실시간 전달
  gemini.py       Gemini 요청, 시스템 프롬프트, 오류 안내
  documents.py    파일 변환 (OpenDocKit)
  images.py       사진 인코딩
  db.py           SQLite
static/           화면 (vendor/ 는 외부 라이브러리)
tests/            테스트: uv run pytest  (API 키가 없어도 됩니다)
```
