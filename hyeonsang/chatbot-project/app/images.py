"""사진을 Gemini 가 읽기 좋은 형태로 인코딩한다.

올릴 때 `encode_image` 로 한 번 정리해서 저장하고, 보낼 때 `split_image` 로 긴 캡처를 읽을 수 있는 크기로 나눈다.
JSON 요청에 넣기 위한 base64 인코딩은 google-genai SDK 가 한다 (`Part.from_bytes`).
"""

import io

from PIL import Image, ImageOps
from pillow_heif import register_heif_opener

register_heif_opener()  # 아이폰 사진(HEIC)

MAX_SIDE = 2048            # 보통 사진의 긴 변
LONG_RATIO = 2.5           # 이보다 길쭉하면 긴 캡처로 본다
LONG_SHORT_SIDE = 1080     # 긴 캡처의 짧은 변 (긴 변은 아래 조각 수만큼까지)
MAX_PIECES = 8
PIECE_RATIO = 1.5          # 조각의 긴 변 / 짧은 변
OVERLAP = 0.1              # 경계에 걸린 글줄이 잘리지 않게 겹치는 비율
MAX_BYTES = 1_200_000      # 보통 사진 한 장. 10장을 붙여도 요청 한도(20MB) 안에 들어온다
MAX_LONG_BYTES = 3_000_000
MAX_PIXELS = 100_000_000


class ImageError(Exception):
    """사용자에게 그대로 보여 줄 수 있는 이미지 오류."""


TOO_LARGE = "사진의 해상도가 너무 높습니다. 크기를 줄여서 올려 주세요."


def _is_long(size: tuple[int, int]) -> bool:
    return max(size) > LONG_RATIO * min(size)


def _save(image: Image.Image, kind: str, **options) -> bytes:
    out = io.BytesIO()
    image.save(out, kind, **options)
    return out.getvalue()


def _flatten(image: Image.Image) -> Image.Image:
    """투명한 부분을 흰색으로 채운다. 그냥 버리면 검게 변해 검은 글씨가 사라진다."""
    if not image.has_transparency_data:
        return image.convert("RGB")
    image = image.convert("RGBA")
    background = Image.new("RGBA", image.size, "white")
    return Image.alpha_composite(background, image).convert("RGB")


def encode_image(data: bytes) -> tuple[bytes, str]:
    """회전을 바로잡고, 크기를 줄이고, PNG 나 JPEG 로 저장한다. (바이트, MIME)

    다시 저장하면서 촬영 위치 같은 메타데이터는 사라진다. 움직이는 GIF 는 첫 장면만 쓴다.
    """
    try:
        with Image.open(io.BytesIO(data)) as image:
            lossless = image.format in {"PNG", "GIF", "BMP", "TIFF"}  # 주로 화면 캡처나 그림
            if image.format == "JPEG" and not _is_long(image.size):
                image.draft("RGB", (MAX_SIDE, MAX_SIDE))  # 1억 화소 사진도 필요한 크기로만 풀어 메모리를 아낀다
            if image.width * image.height > MAX_PIXELS:
                raise ImageError(TOO_LARGE)
            image = _flatten(ImageOps.exif_transpose(image))
    except ImageError:
        raise
    except Image.DecompressionBombError as exc:
        raise ImageError(TOO_LARGE) from exc
    except Exception as exc:  # Pillow 는 손상된 파일에 여러 종류의 예외를 던진다
        raise ImageError("사진을 열 수 없습니다. 파일이 손상되었는지 확인해 주세요.") from exc

    long = _is_long(image.size)
    limit = MAX_LONG_BYTES if long else MAX_BYTES
    if long:
        longest = int(LONG_SHORT_SIDE * PIECE_RATIO * MAX_PIECES * (1 - OVERLAP))
        scale = min(1, LONG_SHORT_SIDE / min(image.size), longest / max(image.size))
        if scale < 1:
            image = image.resize([max(1, round(side * scale)) for side in image.size], Image.Resampling.LANCZOS)
    else:
        image.thumbnail((MAX_SIDE, MAX_SIDE), Image.Resampling.LANCZOS)

    if lossless:  # 캡처의 글자는 무손실이 더 또렷하다. 사진처럼 커지면 JPEG 로 바꾼다
        encoded = _save(image, "PNG")
        if len(encoded) <= limit:
            return encoded, "image/png"
    for quality in (90, 80, 70):
        encoded = _save(image, "JPEG", quality=quality)
        if len(encoded) <= limit:
            break
    while len(encoded) > limit:
        image = image.resize([max(1, round(side * 0.8)) for side in image.size], Image.Resampling.LANCZOS)
        encoded = _save(image, "JPEG", quality=70)
    return encoded, "image/jpeg"


def split_image(data: bytes, mime: str) -> list[bytes]:
    """긴 캡처를 위→아래(또는 왼쪽→오른쪽) 순서의 겹치는 조각으로 나눈다. 보통 사진은 그대로 한 장이다."""
    with Image.open(io.BytesIO(data)) as image:
        if not _is_long(image.size):
            return [data]
        short, length = min(image.size), max(image.size)
        piece = min(length, max(int(short * PIECE_RATIO), length // MAX_PIECES + 1))
        step = max(1, int(piece * (1 - OVERLAP)))
        count = min(MAX_PIECES, 1 + -(-(length - piece) // step))
        pieces = []
        for index in range(count):
            # 첫 조각은 처음에, 마지막 조각은 끝에 맞춘다
            start = round((length - piece) * index / max(1, count - 1))
            box = ((0, start, image.width, start + piece) if image.height == length
                   else (start, 0, start + piece, image.height))
            crop = image.crop(box)
            pieces.append(_save(crop, "PNG") if mime == "image/png" else _save(crop, "JPEG", quality=85))
        return pieces
