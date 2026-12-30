"""업로드한 파일을 모델이 읽을 수 있는 형태로 바꾼다.

- 문서(PDF, HWP, DOCX, PPTX, XLSX …): OpenDocKit 으로 Markdown 으로 변환
- 이미지: Gemini 가 그림을 직접 보도록 크기만 줄여 그대로 보관
"""

import asyncio
import io
from dataclasses import dataclass
from pathlib import Path

from opendockit import (
    IMAGE_EXTENSIONS,
    SUPPORTED_EXTENSIONS,
    ConversionError,
    ConvertOptions,
    GeminiImageDescriber,
    IsolatedConverter,
)
from PIL import Image, ImageOps

from app.config import Settings

IMAGE_TYPES = frozenset(IMAGE_EXTENSIONS) - {".heic", ".heif"}  # HEIC 코덱은 GPL 이라 기본 설치에 없다
ACCEPTED = sorted(SUPPORTED_EXTENSIONS | IMAGE_TYPES)
MAX_IMAGE_SIDE = 2048
MAX_IMAGE_PIXELS = 100_000_000

ERRORS = {
    "unsupported_format": "지원하지 않는 형식의 파일입니다.",
    "encrypted_document": "암호가 걸린 문서입니다. 암호를 해제한 뒤 다시 올려 주세요.",
    "document_too_large": "문서가 너무 크거나 복잡해서 변환할 수 없습니다.",
    "corrupted_document": "파일이 비어 있거나 손상되어 열 수 없습니다.",
    "conversion_failed": "서버 문제로 문서를 변환하지 못했습니다. 잠시 후 다시 시도해 주세요.",
}
# 답변 품질에 영향을 주는 경고만 사용자에게 알린다
WARNINGS = {
    "text_limit": "문서가 길어 앞부분만 읽었습니다.",
    "content_limit": "너무 큰 표나 내용 일부가 제외되었습니다.",
    "needs_ocr": "글자가 이미지로만 된 페이지는 읽지 못했습니다.",
    "pages_unread": "읽지 못한 페이지가 있습니다.",
    "characters_missing": "일부 글자가 빠졌거나 잘못 읽혔을 수 있습니다.",
    "damaged_part": "손상된 부분을 제외하고 읽었습니다.",
    "hidden_content": "숨겨진 시트는 제외했습니다.",
    "attachments_not_read": "문서 안의 첨부파일은 읽지 않았습니다.",
    "images_not_described": "일부 그림은 읽지 못했습니다.",
    "encoding_uncertain": "글자 인코딩을 추정해서 읽었습니다.",
}


class FileError(Exception):
    """사용자에게 그대로 보여 줄 수 있는 업로드 오류."""


@dataclass
class Prepared:
    kind: str
    mime: str
    text: str = ""
    data: bytes | None = None
    warning: str | None = None


def _prepare_image(data: bytes) -> Prepared:
    """회전 정보를 적용하고 긴 변을 줄여 PNG/JPEG 로 다시 저장한다 (위치 등 메타데이터도 함께 사라진다)."""
    try:
        with Image.open(io.BytesIO(data)) as image:
            if image.width * image.height > MAX_IMAGE_PIXELS:
                raise FileError("이미지 해상도가 너무 높습니다.")
            image = ImageOps.exif_transpose(image)
            transparent = image.has_transparency_data
            image = image.convert("RGBA" if transparent else "RGB")
            image.thumbnail((MAX_IMAGE_SIDE, MAX_IMAGE_SIDE))
            out = io.BytesIO()
            if transparent:
                image.save(out, "PNG", optimize=True)
            else:
                image.save(out, "JPEG", quality=90)
    except FileError:
        raise
    except Exception as exc:  # Pillow 는 손상된 파일에 여러 종류의 예외를 던진다
        raise FileError("이미지를 열 수 없습니다. 파일이 손상되었는지 확인해 주세요.") from exc
    return Prepared(kind="image", mime="image/png" if transparent else "image/jpeg", data=out.getvalue())


class DocumentReader:
    """OpenDocKit 변환기. 문제가 있는 파일이 서버를 멈추지 않도록 별도 프로세스에서 변환한다."""

    def __init__(self, converter: IsolatedConverter, settings: Settings, client) -> None:
        self._converter = converter
        self._describer = (GeminiImageDescriber(client, model_name=settings.gemini_model)
                           if client is not None and settings.describe_images else None)
        self._options = ConvertOptions(
            max_file_bytes=settings.max_upload_bytes,
            max_chars=settings.max_document_chars,
            max_images=settings.max_described_images,
            # 설명할 모델이 없으면 그림을 풀어 낼 필요가 없다
            decode_images=self._describer is not None,
        )

    async def prepare(self, data: bytes, name: str) -> Prepared:
        extension = Path(name).suffix.lower()
        if extension in {".heic", ".heif"}:
            raise FileError("HEIC 이미지는 지원하지 않습니다. JPG나 PNG로 바꿔서 올려 주세요.")
        if extension in IMAGE_TYPES:
            return await asyncio.to_thread(_prepare_image, data)
        if extension not in SUPPORTED_EXTENSIONS:
            raise FileError(ERRORS["unsupported_format"])

        try:
            result = await self._converter.convert(data, name, self._options, describer=self._describer, max_concurrency=4)
        except ConversionError as exc:
            raise FileError(ERRORS.get(exc.code, ERRORS["conversion_failed"])) from exc

        # 스캔 PDF 를 못 읽으면 페이지 표시 주석만 남는다. 빈 문서로 보고 이유를 알려 준다.
        if "no_text" in result.warning_codes or not result.text.strip():
            raise FileError("문서에서 읽을 수 있는 글자를 찾지 못했습니다. (스캔한 문서라면 GEMINI_API_KEY와 "
                            "DESCRIBE_IMAGES 설정이 필요합니다.)")
        notes = [WARNINGS[code] for code in dict.fromkeys(result.warning_codes) if code in WARNINGS]
        return Prepared(kind="document", mime="text/markdown", text=result.text, warning=" ".join(notes) or None)
