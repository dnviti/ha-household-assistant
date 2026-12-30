"""HTTPS link with the household server, whose certificate is pinned by its fingerprint. See `docs/server-api.md`."""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from dataclasses import dataclass
import hashlib
import json
import re
import ssl
from typing import Any
from urllib.parse import quote

import aiohttp
from yarl import URL

SHORT_TIMEOUT = aiohttp.ClientTimeout(total=15)
# The server decides how long an answer may take. While it waits for the model it still sends something at least every 15
# seconds, so a minute of silence is a fault.
STREAM_TIMEOUT = aiohttp.ClientTimeout(total=None, connect=15, sock_read=60)
_FINGERPRINT = re.compile(r"[0-9a-f]{64}")


class ServerError(Exception):
    """An error with a code for the program and, when there is one, a sentence for the reader."""

    def __init__(self, code: str, message: str | None = None, status: int = 503) -> None:
        """Without a message the reader gets the translated sentence of the code."""
        super().__init__(f"{code}: {message}" if message else code)
        self.code = code
        self.message = message
        self.status = status


@dataclass(frozen=True, slots=True)
class Person:
    """A user authenticated by Home Assistant, as the server knows them."""

    id: str
    name: str
    language: str
    # Frigate names of the cameras they can see in Home Assistant.
    cameras: tuple[str, ...] = ()


def normalize_url(text: str) -> str:
    """Accept only https://host[:port]; ValueError otherwise."""
    url = URL(text.strip())
    if url.scheme != "https" or not url.host or url.user or url.password:
        raise ValueError("an https address is needed")
    if url.path not in ("", "/") or url.query_string or url.fragment:
        raise ValueError("the address must not have a path")
    return str(url.origin())


async def async_read_fingerprint(url: str) -> str:
    """SHA-256 fingerprint of the certificate the server shows. The token is not sent."""
    target = URL(url)
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    context.check_hostname = False
    context.verify_mode = ssl.CERT_NONE
    try:
        async with asyncio.timeout(10):
            _, writer = await asyncio.open_connection(target.host, target.port, ssl=context)
    except (OSError, TimeoutError) as err:
        raise ServerError("server_unreachable") from err
    try:
        certificate = writer.get_extra_info("ssl_object").getpeercert(binary_form=True)
    finally:
        writer.close()
    return hashlib.sha256(certificate).hexdigest()


def parse_fingerprint(text: str) -> str:
    """From any of the usual ways to write it to 64 lower-case digits; ValueError if it is something else."""
    digits = text.replace(":", "").strip().lower()
    if not _FINGERPRINT.fullmatch(digits):
        raise ValueError("not a SHA-256 fingerprint")
    return digits


def readable_fingerprint(fingerprint: str) -> str:
    """Same format as `openssl x509 -fingerprint -sha256`."""
    digits = fingerprint.upper()
    return ":".join(digits[i : i + 2] for i in range(0, len(digits), 2))


class Client:
    """Calls to the server. The token and the headers of a person are only written here."""

    def __init__(
        self,
        session: aiohttp.ClientSession,
        url: str,
        token: str,
        fingerprint: str,
        outcome: Callable[[str | None], None] | None = None,
    ) -> None:
        """`outcome` gets the code of every error, or None when the server answered."""
        self._session = session
        self._url = url
        self._token = token
        self._fingerprint = aiohttp.Fingerprint(bytes.fromhex(fingerprint))
        self._outcome = outcome or (lambda _code: None)

    async def open(
        self,
        method: str,
        path: str,
        *,
        person: Person | None = None,
        timeout: aiohttp.ClientTimeout = SHORT_TIMEOUT,
        extra: dict[str, str] | None = None,
        **options: Any,
    ) -> aiohttp.ClientResponse:
        """A successful answer still to be read; the caller closes it."""
        headers = {**(extra or {}), "Authorization": f"Bearer {self._token}"}
        if person is not None:
            headers["X-User-Id"] = person.id
            headers["X-User-Name"] = quote(person.name)
            headers["X-User-Language"] = person.language
            headers["X-User-Cameras"] = ",".join(person.cameras)
        try:
            response = await self._session.request(
                method,
                f"{self._url}{path}",
                headers=headers,
                ssl=self._fingerprint,
                allow_redirects=False,
                timeout=timeout,
                **options,
            )
        except aiohttp.ServerFingerprintMismatch as err:
            self._outcome("different_certificate")
            raise ServerError("different_certificate") from err
        except (aiohttp.ClientError, OSError, TimeoutError) as err:
            self._outcome("server_unreachable")
            raise ServerError("server_unreachable") from err

        if response.status < 300:
            self._outcome(None)
            return response
        try:
            error = await _read_error(response)
        finally:
            response.close()
        self._outcome(error.code)
        raise error

    async def json(self, method: str, path: str, **options: Any) -> dict[str, Any]:
        """A short call with a JSON answer."""
        response = await self.open(method, path, **options)
        try:
            data = await response.json()
        except (aiohttp.ClientError, OSError, TimeoutError, ValueError) as err:
            raise ServerError("server_unreachable") from err
        finally:
            response.close()
        if not isinstance(data, dict):
            raise ServerError("invalid_answer")
        return data


async def _read_error(response: aiohttp.ClientResponse) -> ServerError:
    if response.status == 401:
        # Never a 401 to the browser: it would think that the Home Assistant login has expired.
        return ServerError("wrong_token")
    try:
        data = json.loads(await response.content.read(16_384))
        code, message = str(data["code"]), str(data["message"])
    except aiohttp.ClientError, OSError, TimeoutError, ValueError, KeyError, TypeError:
        code, message = "server_error", None
    return ServerError(code, message, response.status if response.status >= 400 else 503)
