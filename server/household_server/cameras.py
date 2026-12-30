"""Frigate cameras, read only: events, frames and clips.

Only GET, only on the paths written here. The configuration of Frigate contains the passwords of the cameras: names, zones and
labels are read from it, and the rest does not leave `_config`.
"""

import asyncio
import base64
import logging
import re
import secrets
import time
from collections import Counter, OrderedDict
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path

import aiohttp

from .db import Database
from .errors import ServiceError, invalid, not_found
from .languages import say
from .settings import Settings

log = logging.getLogger(__name__)
WAIT_S = 15
MAX_IMAGES = 12
MAX_EVENTS = 500
HEIGHT = 576  # about 1024 wide
CLIP_S = 60
MAX_CLIP = 200 * 1024 * 1024
MAX_FOLDER = 400 * 1024 * 1024
CLIP_KEPT_S = 900
# Other names of the labels of Frigate.
LABELS = {"people": "person", "motorbike": "motorcycle", "bike": "bicycle", "van": "truck", "lorry": "truck", "parcel": "package"}


@dataclass
class Look:
    """What a turn needs: who looks, with which permissions, and how many images were already seen."""

    conversation: str
    allowed: frozenset[str]
    send: object
    images: int = 0
    media: list[dict] = field(default_factory=list)
    outside_content: bool = False  # a tool gave the model words written by others


def _absent() -> ServiceError:
    return ServiceError(503, "cameras_unavailable", say("cameras_unavailable"))


class Cameras:
    def __init__(self, settings: Settings, db: Database):
        self._settings = settings
        self._db = db
        self._folder = settings.sessions / "media"
        self._http: aiohttp.ClientSession | None = None
        self._names: tuple[str, float, dict] | None = None
        # Pictures of "now" may be in no recording: the last ones stay in memory.
        self._now: OrderedDict[str, bytes] = OrderedDict()
        self._downloads: dict[str, asyncio.Lock] = {}

    @property
    def _url(self) -> str:
        return self._settings.home.frigate_url

    @property
    def active(self) -> bool:
        return bool(self._url)

    def start(self) -> None:
        self._folder.mkdir(mode=0o700, parents=True, exist_ok=True)
        for f in self._folder.iterdir():
            f.unlink()

    async def close(self) -> None:
        if self._http:
            await self._http.close()

    # --- Frigate -----------------------------------------------------------

    async def _get(self, path: str, wait_s: float = WAIT_S, to_file: Path | None = None, **params):
        if self._http is None:
            self._http = aiohttp.ClientSession()
        try:
            async with self._http.get(f"{self._url}/api/{path}", params=params, allow_redirects=False,
                                      timeout=aiohttp.ClientTimeout(total=wait_s)) as r:
                if r.status in (400, 404):
                    return None
                if r.status != 200:
                    raise _absent()
                if r.content_type == "application/json":
                    return await r.json()
                if to_file is None:
                    return await r.read()
                total = 0
                with to_file.open("wb") as f:
                    async for b in r.content.iter_chunked(1 << 18):
                        total += len(b)
                        if total > MAX_CLIP:
                            raise ServiceError(413, "media_too_large", say("clip_too_large"))
                        f.write(b)
                return total
        except (aiohttp.ClientError, TimeoutError, ValueError) as err:
            log.warning("Frigate: %s", type(err).__name__)
            raise _absent() from err

    async def _config(self) -> dict[str, dict]:
        if self._names is None or self._names[0] != self._url or time.monotonic() - self._names[1] > 300:
            raw = await self._get("config") or {}
            self._names = (self._url, time.monotonic(), {
                n: {"zones": sorted(c.get("zones") or {}), "labels": (c.get("objects") or {}).get("track") or [],
                    "records": bool((c.get("record") or {}).get("enabled"))}
                for n, c in (raw.get("cameras") or {}).items() if re.fullmatch(r"[A-Za-z0-9_-]{1,64}", n)})
        return self._names[2]

    async def _visible(self, s: Look, wanted: list[str] | None = None) -> dict[str, dict]:
        if not s.allowed:
            raise ServiceError(403, "cameras_not_allowed", "This person is not allowed to see the cameras.")
        own = {n: c for n, c in (await self._config()).items() if n in s.allowed}
        if wanted and (unknown := set(wanted) - set(own)):
            raise invalid(f"Cameras not available: {', '.join(sorted(unknown))}. There are: {', '.join(own)}.")
        if not own:
            raise ServiceError(403, "cameras_not_allowed", "There is no camera for this person.")
        return {n: own[n] for n in wanted} if wanted else own

    # --- times --------------------------------------------------------------

    def _instant(self, text: str, end: bool = False) -> float:
        """Household time. A day without a time means from its start, or until its end."""
        try:
            when = datetime.fromisoformat(text)
        except ValueError:
            raise invalid(f"Date not valid: {text}.") from None
        if end and len(text) == 10:
            when += timedelta(days=1)
        return when.replace(tzinfo=self._settings.home.zone).timestamp()

    def _time(self, ts: float) -> str:
        return datetime.fromtimestamp(ts, self._settings.home.zone).strftime("%Y-%m-%d %H:%M:%S")

    def _period(self, start: str, end: str) -> tuple[float, float]:
        first, last = self._instant(start), min(self._instant(end, end=True), time.time())
        if first >= last:
            raise invalid("The period is in the future, or the dates are swapped.")
        return first, last

    async def _recordings_since(self, names) -> dict[str, str | None]:
        out = {}
        for n in names:
            days = [d["day"] for d in await self._get(f"{n}/recordings/summary") or [] if d.get("day")]
            out[n] = min(days, default=None)
        return out

    # --- tools --------------------------------------------------------------

    async def status(self, s: Look) -> dict:
        names = await self._visible(s)
        live = ((await self._get("stats")) or {}).get("cameras") or {}
        since = await self._recordings_since(names)
        return {"now": self._time(time.time()), "cameras": [
            {"name": n, "zones": c["zones"], "labels": c["labels"], "records": c["records"],
             "working": ((live.get(n) or {}).get("camera_fps") or 0) > 0, "first_recording": since[n]}
            for n, c in names.items()],
            "note": "Recording may happen only when something moves: an hour without recordings is not necessarily a fault."}

    def _event(self, e: dict) -> dict:
        d = e.get("data") or {}
        sub, plate = e.get("sub_label"), d.get("recognized_license_plate")
        end = e.get("end_time")
        return {"id": e["id"], "camera": e["camera"], "label": e["label"],
                "sub_label": sub[0] if isinstance(sub, list) else sub, "plate": plate[0] if isinstance(plate, list) else plate,
                "zones": e.get("zones") or [], "start": self._time(e["start_time"]),
                "end": self._time(end) if end else "in progress", "duration_s": round(end - e["start_time"]) if end else None,
                "score": round(d.get("top_score") or d.get("score") or 0, 2),
                "description": (d.get("description") or "")[:500] or None,
                "picture": bool(e.get("has_snapshot")), "video": bool(e.get("has_clip"))}

    async def events(self, s: Look, start: str, end: str, cameras=None, labels=None, zones=None, plate=None, text=None,
                     limit: int = 20) -> dict:
        names = await self._visible(s, cameras)
        first, last = self._period(start, end)
        filters = {"cameras": ",".join(names), "after": f"{first:.0f}", "before": f"{last:.0f}", "limit": str(MAX_EVENTS),
                   "include_thumbnails": "0"}
        if labels:
            filters["labels"] = ",".join(LABELS.get(x.lower(), x.lower()) for x in labels)
        if zones:
            filters["zones"] = ",".join(zones)
        notes, found = [], None
        if text:
            try:
                found = await self._get("events/search", query=text, **filters | {"limit": str(limit)})
            except ServiceError:
                notes.append("The search by description does not answer: these are all the events of the period.")
        if found is None:
            found = await self._get("events", **filters) or []
        # The filter on the cameras is repeated here: the permission does not depend on Frigate.
        events = [self._event(e) for e in found if e.get("camera") in names]
        if plate:
            wanted = re.sub(r"[^A-Z0-9]", "", plate.upper())
            events = [e for e in events if e["plate"] and wanted in re.sub(r"[^A-Z0-9]", "", e["plate"].upper())]
        since = await self._recordings_since(names)
        if any(d is None or self._instant(d) > first for d in since.values()):
            notes.append("For part of the period there are no (more) recordings: they are kept for a limited time.")
        return {"start": self._time(first), "end": self._time(last), "cameras": list(names), "total": len(events),
                "total_is_minimum": len(found) >= MAX_EVENTS, "by_label": Counter(e["label"] for e in events),
                "by_camera": Counter(e["camera"] for e in events), "events": events[:limit], "more": len(events) > limit,
                "first_recording": since, "notes": notes}

    async def look(self, s: Look, event_id=None, camera=None, when=None, start=None, end=None, count: int = 3) -> list[dict]:
        if sum(map(bool, (event_id, when, start and end))) != 1 or (not event_id and not camera):
            raise invalid("Give event_id, or camera with when, or camera with start and end.")
        left = MAX_IMAGES - s.images
        if left <= 0:
            raise invalid(f"{MAX_IMAGES} images were already looked at for this message: answer with what was seen.")
        count = min(count, left)
        await self._visible(s, [camera] if camera else None)
        if event_id:
            seen = await self._event_pictures(s, event_id, count)
        elif when == "now":
            picture = await self._get(f"{camera}/latest.jpg", height=str(HEIGHT))
            seen = [(picture, {"camera": camera, "start": time.time()}, "live")]
        elif when:
            seen = await self._frames(camera, [self._instant(when)])
        else:
            first, last = self._period(start, end)
            step = (last - first) / count
            seen = await self._frames(camera, [first + step * (i + 0.5) for i in range(count)])
        rows, images = [], []
        for picture, reference, source in seen:
            row = {"camera": reference["camera"], "time": self._time(reference["start"]), "source": source}
            if not picture:
                rows.append(row | {"image": None, "note": "no recording at that instant"})
                continue
            s.images += 1
            rows.append(row | {"image": len(images) + 1})
            images.append({"type": "image", "mimeType": "image/jpeg", "data": base64.b64encode(picture).decode()})
            m = await self._cite(s, "image", **reference)
            if source == "live":
                self._now[m] = picture
                while len(self._now) > 40:
                    self._now.popitem(last=False)
        clips = sum(m["type"] == "clip" for m in s.media)
        text = {"images": rows, "note": "The images follow in this order. The right time is `time`, not the one printed inside the image.",
                "already_in_chat": f"Below your answer the person sees {len(images)} images"
                + (f" and {clips} videos, which can be played from there." if clips else ".")}
        return [text, *images]

    async def _event_pictures(self, s: Look, event_id: str, count: int) -> list[tuple]:
        e = await self._get(f"events/{event_id}")
        if not e or e.get("camera") not in await self._visible(s):
            raise not_found("event", event_id)
        first, last = e["start_time"], e.get("end_time") or time.time()
        reference = {"camera": e["camera"], "label": e["label"], "event_id": e["id"]}
        seen = []
        if e.get("has_snapshot"):
            picture = await self._get(f"events/{event_id}/snapshot.jpg", height=str(HEIGHT))
            moment = (e.get("data") or {}).get("snapshot_frame_time") or first
            seen.append((picture, reference | {"start": moment}, "picture of the event"))
        if e.get("has_clip"):
            await self._cite(s, "clip", **reference, start=first, end=min(last, first + CLIP_S))
            n = count - len(seen)
            seen += await self._frames(e["camera"], [first + (last - first) * (i + 1) / (n + 1) for i in range(n)], e["label"])
        return seen

    async def _frames(self, camera: str, instants: list[float], label: str = "") -> list[tuple]:
        # One at a time: the computer with Frigate is already busy.
        return [(await self._get(f"{camera}/recordings/{t:.0f}/snapshot.jpg", height=str(HEIGHT)),
                 {"camera": camera, "start": float(f"{t:.0f}"), "label": label}, "recording") for t in instants]

    # --- media for the page -------------------------------------------------

    async def _cite(self, s: Look, type: str, camera: str, start: float, end: float | None = None, label: str = "",
                    event_id: str | None = None) -> str:
        key = secrets.token_hex(16)
        async with self._db.transaction() as cur:
            await cur.execute("INSERT INTO media (id, conversation_id, type, camera, start_at, end_at, label, event_id) "
                              "VALUES (%s, %s, %s, %s, %s, %s, %s, %s)",
                              (key, s.conversation, type, camera, start, end, label, event_id))
        m = {"id": key, "type": type, "camera": camera, "start": self._iso(start), "end": self._iso(end) if end else None,
             "label": label}
        s.media.append(m)
        s.send("media", **m)
        return key

    @staticmethod
    def _iso(ts: float) -> str:
        return datetime.fromtimestamp(ts, UTC).strftime("%Y-%m-%dT%H:%M:%SZ")

    async def open(self, user_id: str, allowed: frozenset[str], media_id: str, thumbnail: bool) -> tuple[str, bytes | Path]:
        """(MIME type, content or file). Only for who has the conversation and may still see the camera."""
        async with self._db.transaction() as cur:
            await cur.execute("SELECT m.* FROM media m JOIN conversations c ON c.id = m.conversation_id "
                              "WHERE m.id = %s AND c.user_id = %s", (media_id, user_id))
            m = await cur.fetchone()
        if m is None or m["camera"] not in allowed or not self.active:
            raise not_found("media")
        if m["type"] == "clip" and not thumbnail:
            return "video/mp4", await self._clip(m)
        if media_id in self._now:
            return "image/jpeg", self._now[media_id]
        if m["event_id"]:
            picture = await self._get(f"events/{m['event_id']}/" + ("thumbnail.jpg" if thumbnail else "snapshot.jpg"))
        else:
            picture = await self._get(f"{m['camera']}/recordings/{m['start_at']:.0f}/snapshot.jpg",
                                      height="240" if thumbnail else "1080")
        if not picture:
            raise self._expired()
        return "image/jpeg", picture

    async def _clip(self, m: dict) -> Path:
        """Frigate cannot send a part of a clip: a copy is kept for a while, so that the player can jump."""
        self._thin_out(m["id"])
        file = self._folder / f"{m['id']}.mp4"
        async with self._downloads.setdefault(m["id"], asyncio.Lock()):
            if not file.exists():
                incoming = file.with_suffix(".incoming")
                try:
                    if not await self._get(f"{m['camera']}/start/{m['start_at']:.0f}/end/{m['end_at']:.0f}/clip.mp4", wait_s=60,
                                           to_file=incoming):
                        raise self._expired()
                    incoming.rename(file)
                finally:
                    incoming.unlink(missing_ok=True)
        return file

    def _thin_out(self, keep: str) -> None:
        files = sorted(((f.stat().st_mtime, f.stat().st_size, f) for f in self._folder.glob("*.mp4")), reverse=True)
        total = 0
        for when, size, f in files:
            total += size
            if f.stem != keep and (time.time() - when > CLIP_KEPT_S or total > MAX_FOLDER):
                f.unlink(missing_ok=True)
                self._downloads.pop(f.stem, None)

    @staticmethod
    def _expired() -> ServiceError:
        return ServiceError(410, "media_expired", say("media_expired"))
