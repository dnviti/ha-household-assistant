"""Files uploaded in the chat: recognised by their content, kept once per fingerprint."""

import asyncio
import base64
import codecs
import hashlib
import logging
import os
import re
import tempfile
import time
import unicodedata
from pathlib import Path

from .db import Database
from .errors import ServiceError, invalid, not_found
from .languages import say

log = logging.getLogger(__name__)
MAX_SIZE = 25 * 1024 * 1024
MAX_MODEL_IMAGE = 12 * 1024 * 1024
MAX_TEXT = 2_000_000
PDF_S = 60
MAX_TEXT_PAGES = 300
# With fewer letters than this per page it is a scan: it may only have the signature of the app that made it.
MIN_LETTERS_PER_PAGE = 25
PAGES = 4  # of a scan, at a time
PAGE_SIDE = 1568  # OMP would reduce to this side anyway
MAX_PAGE = 4 * 1024 * 1024
# In all less than the silence allowed to the model when there is a fallback (60 s).
QUEUE_S, INFO_S, PAGE_S, PAGES_S = 10, 10, 15, 35
MEMORY_KB = 768 * 1024
PATH = re.compile(r"[0-9a-f]{2}/[0-9a-f]{64}")


def recognise(start: bytes) -> str | None:
    """Type from the content: the name and the headers of the browser do not count."""
    if start.startswith(b"\x89PNG\r\n\x1a\n"):
        return "image/png"
    if start.startswith(b"\xff\xd8\xff"):
        return "image/jpeg"
    if start[:6] in (b"GIF87a", b"GIF89a"):
        return "image/gif"
    if start[:4] == b"RIFF" and start[8:12] == b"WEBP":
        return "image/webp"
    if b"%PDF-" in start[:1024]:
        return "application/pdf"
    if start[4:8] == b"ftyp" or b"\0" in start:
        return None
    try:
        codecs.getincrementaldecoder("utf-8")().decode(start)
    except UnicodeDecodeError:
        # Old Windows texts: allowed when they have no control characters.
        if re.search(rb"[\x01-\x08\x0e-\x1f\x7f]", start):
            return None
    return "text/plain"


def clean_name(name: str) -> str:
    name = re.split(r"[\\/]", name)[-1]
    name = "".join(c for c in name if unicodedata.category(c)[0] != "C").strip()
    return name[-200:] or "attachment"


async def _poppler(*command: str, limit: int, seconds: float, errors: bool = False) -> bytes:
    """A poppler program in its own process, with limited memory and time: a broken or hostile PDF does not block the server.
    Returns what it managed to write; with `errors` the error messages too."""
    process = await asyncio.create_subprocess_exec(
        "sh", "-c", f'ulimit -v {MEMORY_KB}; exec "$@"', "sh", *command,
        stdin=asyncio.subprocess.DEVNULL, stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.STDOUT if errors else asyncio.subprocess.DEVNULL,
        env={"PATH": os.environ.get("PATH", "/usr/bin"), "LANG": "C.UTF-8"})
    pieces, total = [], 0
    try:
        async with asyncio.timeout(seconds):
            while total < limit and (b := await process.stdout.read(65536)):
                pieces.append(b)
                total += len(b)
    except TimeoutError:
        pass  # What arrived so far is kept.
    finally:
        if process.returncode is None:
            try:
                process.kill()
            except ProcessLookupError:
                pass
        await process.wait()
    return b"".join(pieces)


async def _pdf_text(path: Path) -> str:
    return (await _poppler("pdftotext", "-q", "-layout", "-enc", "UTF-8", "-l", str(MAX_TEXT_PAGES), str(path), "-",
                           limit=MAX_TEXT, seconds=PDF_S)).decode("utf-8", "ignore")


def _tidy(text: str) -> str:
    text = text.replace("\0", "").replace("\f", "\n\n").replace("\r\n", "\n")
    return re.sub(r"\n{3,}", "\n\n", re.sub(r"[ \t]{3,}", "  ", text)).strip()[:MAX_TEXT]


class Attachments:
    def __init__(self, db: Database, folder: Path):
        self._db = db
        self._folder = folder
        self._drawing = asyncio.Lock()  # one scan at a time: the computer may be small
        self._swap = asyncio.Lock()  # a file is not removed while someone uploads the same one

    async def save(self, user_id: str, name: str, pieces) -> dict:
        """`pieces`: asynchronous iterator of bytes."""
        name = clean_name(name)
        fd, temporary = tempfile.mkstemp(prefix=".incoming-", dir=self._folder)
        temporary = Path(temporary)
        try:
            fingerprint, size, start = hashlib.sha256(), 0, b""
            with os.fdopen(fd, "wb") as f:
                async for b in pieces:
                    size += len(b)
                    if size > MAX_SIZE:
                        raise ServiceError(413, "attachment_too_large", say("file_too_large"))
                    if len(start) < 4096:
                        start += b
                    fingerprint.update(b)
                    f.write(b)
                f.flush()
                await asyncio.to_thread(os.fsync, f.fileno())
            if not size:
                raise invalid(say("file_empty"))
            mime = recognise(start)
            if mime is None:
                raise ServiceError(415, "format_not_allowed", say("file_not_allowed"))
            sha = fingerprint.hexdigest()
            async with self._db.transaction() as cur:
                await cur.execute("SELECT id, name, mime, size FROM attachments WHERE sha256 = %s AND created_by = %s",
                                  (sha, user_id))
                if row := await cur.fetchone():
                    return row
            text = ""
            if mime == "application/pdf":
                text = await _pdf_text(temporary)
            elif mime == "text/plain":
                raw = await asyncio.to_thread(temporary.read_bytes)
                try:
                    text = raw.decode("utf-8-sig")
                except UnicodeDecodeError:
                    text = raw.decode("cp1252", "replace")
            relative = f"{sha[:2]}/{sha}"
            final = self._folder / relative
            async with self._swap, self._db.transaction() as cur:
                final.parent.mkdir(mode=0o700, exist_ok=True)
                os.replace(temporary, final)
                # The same file sent twice: the first wins.
                await cur.execute(
                    "INSERT INTO attachments (name, mime, size, sha256, path, extracted_text, created_by) "
                    "VALUES (%s, %s, %s, %s, %s, %s, %s) ON DUPLICATE KEY UPDATE id = LAST_INSERT_ID(id)",
                    (name, mime, size, sha, relative, _tidy(text), user_id))
                return {"id": cur.lastrowid, "name": name, "mime": mime, "size": size}
        finally:
            temporary.unlink(missing_ok=True)

    async def remove_files(self, paths: set[str]) -> None:
        """After deleting their rows. The same file may still serve someone else: then it stays."""
        for p in paths:
            try:
                async with self._swap:
                    async with self._db.transaction() as cur:
                        await cur.execute("SELECT 1 FROM attachments WHERE path = %s LIMIT 1", (p,))
                        needed = await cur.fetchone()
                    if not needed and PATH.fullmatch(p):
                        (self._folder / p).unlink(missing_ok=True)
            except (ServiceError, OSError) as err:
                log.warning("File of a deleted attachment not removed (%s)", type(err).__name__)

    async def row(self, user_id: str, attachment_id: int) -> dict:
        """Only one's own files, or those that became part of the shared archive."""
        async with self._db.transaction() as cur:
            await cur.execute(
                "SELECT id, entry_id, name, mime, size, path, extracted_text FROM attachments "
                "WHERE id = %s AND (created_by = %s OR entry_id IS NOT NULL)", (attachment_id, user_id))
            row = await cur.fetchone()
        if row is None:
            raise not_found("attachment", attachment_id)
        row["file"] = self._folder / row["path"]
        return row

    async def image(self, row: dict) -> dict:
        """The image in the format of OMP, which reduces it by itself before sending it to the model."""
        if row["size"] > MAX_MODEL_IMAGE:
            raise ServiceError(413, "attachment_too_large", say("image_too_heavy", name=row["name"]))
        try:
            raw = await asyncio.to_thread(row["file"].read_bytes)
        except OSError as err:
            raise not_found("file", row["id"]) from err
        return _for_omp(raw, row["mime"])

    async def scan(self, row: dict) -> int:
        """How many pages has a PDF to look at as images, because it has no text. 0: its text is read."""
        if row["mime"] != "application/pdf":
            return 0
        letters = len(re.sub(r"[\W_]+", "", row["extracted_text"][:100_000]))
        if letters >= MIN_LETTERS_PER_PAGE * MAX_TEXT_PAGES:
            return 0
        output = await _poppler("pdfinfo", str(row["file"]), limit=20_000, seconds=INFO_S, errors=True)
        found = re.search(rb"^Pages:\s+([1-9]\d{0,6})\s*$", output, re.M)
        if found:
            pages = int(found[1])
            return pages if letters < MIN_LETTERS_PER_PAGE * min(pages, MAX_TEXT_PAGES) else 0
        if letters:
            return 0
        if b"Incorrect password" in output:
            raise ServiceError(422, "pdf_protected", say("pdf_protected"))
        raise ServiceError(422, "pdf_unreadable", say("pdf_unreadable"))

    async def pages(self, row: dict, total: int, first: int, count: int, limit: int = MAX_MODEL_IMAGE
                    ) -> tuple[dict, list[dict]]:
        """The pages of a scan from `first` on: (what can be seen, images). They stay in memory, never on disk."""
        if first > total:
            raise invalid(f"The PDF has {total} pages.")
        try:
            async with asyncio.timeout(QUEUE_S):
                await self._drawing.acquire()
        except TimeoutError:
            raise ServiceError(503, "busy", say("scan_busy")) from None
        seen, unreadable, images, n = [], [], [], first
        try:
            start = time.monotonic()
            while n <= min(total, first + count - 1) and (n == first or time.monotonic() - start < PAGES_S - PAGE_S):
                picture = await _poppler(
                    "pdftoppm", "-q", "-jpeg", "-cropbox", "-scale-to", str(PAGE_SIDE), "-f", str(n), "-l", str(n),
                    str(row["file"]), limit=MAX_PAGE, seconds=PAGE_S)
                if not (picture.startswith(b"\xff\xd8") and picture.endswith(b"\xff\xd9")):
                    unreadable.append(n)  # too heavy, too slow or damaged
                elif len(picture) > limit:
                    break
                else:
                    limit -= len(picture)
                    seen.append(n)
                    images.append(_for_omp(picture, "image/jpeg"))
                n += 1
        finally:
            self._drawing.release()
        data = {"scan": "Without text: the pages seen are images, in this order.", "pages": total, "pages_seen": seen}
        if unreadable:
            data["pages_unreadable"] = unreadable
        if n <= total:
            data["continue_at"] = n
            data["note"] = ("The oldest images disappear when others arrive: before going on with read_attachment "
                            f"offset={n}, save the facts of these pages.")
        return data, images


def _for_omp(image: bytes, mime: str) -> dict:
    return {"type": "image", "mimeType": mime, "data": base64.b64encode(image).decode()}
