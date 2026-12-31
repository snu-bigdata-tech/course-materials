import io

import pytest
from conftest import chunk
from PIL import Image, ImageDraw

from app import images
from app.images import MAX_BYTES, ImageError, encode_image, split_image


def save(image, kind="PNG", **options):
    out = io.BytesIO()
    image.save(out, kind, **options)
    return out.getvalue()


def load(data):
    return Image.open(io.BytesIO(data)).convert("RGB")


def noise(size):  # 압축이 잘 안 되는, 사진 같은 그림
    return Image.merge("RGB", [Image.effect_noise(size, 90) for _ in range(3)])


def halves(size=(400, 200)):
    image = Image.new("RGB", size, "blue")
    image.paste("red", (0, 0, size[0] // 2, size[1]))
    return image


def near(pixel, color):
    return all(abs(a - b) < 40 for a, b in zip(pixel, color, strict=True))


def test_phone_photo_is_rotated_and_metadata_removed():
    exif = Image.Exif()
    exif[0x0112] = 6                      # 시계 방향으로 90도 돌려서 봐야 하는 사진
    exif.get_ifd(0x8825)[1] = "N"         # GPS
    data, mime = encode_image(save(halves(), "JPEG", exif=exif))
    image = load(data)
    assert mime == "image/jpeg" and image.size == (200, 400)
    assert near(image.getpixel((100, 50)), (255, 0, 0)) and near(image.getpixel((100, 350)), (0, 0, 255))
    assert not Image.open(io.BytesIO(data)).getexif()


def test_heic():
    data, mime = encode_image(save(halves(), "HEIF"))
    assert mime == "image/jpeg" and near(load(data).getpixel((50, 100)), (255, 0, 0))


def test_transparent_background_becomes_white():
    data, mime = encode_image(save(Image.new("RGBA", (100, 100), (0, 0, 0, 0))))
    assert mime == "image/png" and load(data).getpixel((5, 5)) == (255, 255, 255)


@pytest.mark.parametrize("kind", ["PNG", "JPEG"])
def test_large_photo_fits_the_size_limit(kind):
    data, mime = encode_image(save(noise((3000, 2400)), kind))
    assert mime == "image/jpeg" and len(data) <= MAX_BYTES
    assert max(load(data).size) >= 1300


def test_long_capture_keeps_its_width_and_is_split_without_gaps():
    source = Image.new("RGB", (1080, 9000), "white")
    draw = ImageDraw.Draw(source)
    for y in range(0, 9000, 100):  # 줄마다 다른 밝기로 위치를 표시
        draw.rectangle((0, y, 1080, y + 99), fill=(y // 100 * 2,) * 3)
    data, mime = encode_image(save(source))
    assert load(data).size == (1080, 9000)
    pieces = [load(p) for p in split_image(data, mime)]
    assert 1 < len(pieces) <= images.MAX_PIECES
    rows = [[p.getpixel((5, y))[0] // 2 for y in range(p.height)] for p in pieces]
    assert rows[0][0] == 0 and rows[-1][-1] == 89
    for upper, lower in zip(rows, rows[1:], strict=False):
        assert lower[0] < upper[-1]  # 앞 조각의 끝과 겹친다


@pytest.mark.parametrize("size", [(500, 60000), (30000, 200), (1, 5000), (1, 1)])
def test_extreme_shapes(size):
    data, mime = encode_image(save(Image.new("RGB", size, "red")))
    pieces = split_image(data, mime)
    assert 1 <= len(pieces) <= images.MAX_PIECES and all(load(p).width for p in pieces)


def test_damaged_and_huge_images(monkeypatch):
    with pytest.raises(ImageError, match="손상"):
        encode_image(save(noise((300, 300)), "JPEG")[:2000])
    monkeypatch.setattr(images, "MAX_PIXELS", 1000)
    with pytest.raises(ImageError, match="해상도"):
        encode_image(save(Image.new("RGB", (100, 100))))


def test_photos_are_labelled_in_order_before_the_question(chat, gemini):
    ids = [chat.upload(name, save(halves())).json()["id"] for name in ("앞면.png", "뒷면.png")]
    ids.append(chat.upload("긴 캡처.png", save(Image.new("RGB", (500, 3000), "white"))).json()["id"])
    cid = chat.send("비교해 줘", attachment_ids=ids).json()["id"]
    chat.wait(cid)
    parts = gemini.requests[-1].contents[0].parts
    labels = [p.text for p in parts if p.text]
    assert labels[:2] == ["[사진 1: 앞면.png]", "[사진 2: 뒷면.png]"]
    pieces = labels[2:-2]
    assert "모두 3장" in labels[-2]
    assert len(pieces) > 1 and pieces[0] == f"[사진 3: 긴 캡처.png — 긴 사진 한 장의 1/{len(pieces)} 조각]"
    assert parts[1].inline_data.mime_type == "image/png" and parts[-1].text == "비교해 줘"

    gemini.answer = [chunk("네", finish="STOP")]
    chat.send("앞면은 무슨 색이야?", cid)  # 다음 질문에서도 사진을 다시 본다
    chat.wait(cid)
    assert gemini.requests[-1].contents[0].parts[1].inline_data.data == parts[1].inline_data.data


def test_ten_large_photos_are_all_sent(chat, gemini):
    data = save(noise((2048, 1536)), "JPEG", quality=95)
    ids = [chat.upload(f"{i}.jpg", data).json()["id"] for i in range(10)]
    cid = chat.send("모두 설명해 줘", attachment_ids=ids).json()["id"]
    chat.wait(cid)
    assert sum(1 for p in gemini.requests[-1].contents[0].parts if p.inline_data) == 10


def test_photo_only_title_sees_the_photo(chat, gemini):
    seen = []
    original = gemini.generate_content

    async def spy(**request):
        seen.append(request["contents"])
        return await original(**request)

    gemini.generate_content = spy
    photo = chat.upload("IMG_0001.png", save(halves())).json()["id"]
    chat.wait(chat.send("", attachment_ids=[photo]).json()["id"])
    assert seen[0][0].inline_data and "IMG_0001" not in seen[0][1]
