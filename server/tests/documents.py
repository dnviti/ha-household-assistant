"""Fake photos and documents."""

import io

from PIL import Image, ImageDraw, ImageFont

A4 = (1240, 1754)
PNG = bytes.fromhex("89504e470d0a1a0a0000000d49484452000000010000000108060000001f15c4890000000d49444154789c6360f8cfc0"
                    "f01f0005050102cf9e2b2f0000000049454e44ae426082")


def pdf(*lines: str, encrypted: bool = False) -> bytes:
    """A page with real text. `encrypted`: no password opens the file."""
    body = "BT /F1 12 Tf 14 TL 20 {} Td {} ET".format(20 + 14 * len(lines), " ".join(f"({r}) Tj T*" for r in lines)).encode("cp1252")
    objects = [b"<</Type/Catalog/Pages 2 0 R>>", b"<</Type/Pages/Kids[3 0 R]/Count 1>>",
               b"<</Type/Page/Parent 2 0 R/MediaBox[0 0 500 %d]/Contents 4 0 R/Resources<</Font<</F1 5 0 R>>>>>>"
               % (60 + 14 * len(lines)),
               b"<</Length %d>>stream\n%s\nendstream" % (len(body), body),
               b"<</Type/Font/Subtype/Type1/BaseFont/Helvetica/Encoding/WinAnsiEncoding>>"]
    closing = b""
    if encrypted:
        objects.append(b"<</Filter/Standard/V 1/R 2/P -4/O<%s>/U<%s>>>" % (b"11" * 32, b"22" * 32))
        closing = b"/Encrypt 6 0 R/ID[<%s><%s>]" % (b"33" * 16, b"33" * 16)
    out, places = b"%PDF-1.4\n", []
    for i, o in enumerate(objects, 1):
        places.append(len(out))
        out += b"%d 0 obj%s endobj\n" % (i, o)
    start, count = len(out), len(objects) + 1
    out += b"xref\n0 %d\n0000000000 65535 f \n" % count + b"".join(b"%010d 00000 n \n" % p for p in places)
    return out + b"trailer<</Size %d/Root 1 0 R%s>>\nstartxref\n%d\n%%%%EOF" % (count, closing, start)


def scan(pages: int) -> bytes:
    """A PDF made only of images, like those of a scanner."""
    first, *others = [_page(f"Page {n}") for n in range(1, pages + 1)]
    b = io.BytesIO()
    first.save(b, "PDF", save_all=True, append_images=others, resolution=150)
    return b.getvalue()


def _page(text: str) -> Image.Image:
    i = Image.new("RGB", A4, "white")
    ImageDraw.Draw(i).text((60, 60), text, "black", ImageFont.load_default(40))
    return i
