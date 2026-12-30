"""The assistant behind an H-Buddy speaker. Loaded only when the H-Buddy integration is there.

H-Buddy keeps the link, the audio and the rule for confirmations; here is what the voice may see and do. The recording of
whoever speaks goes only to the voice provider and is not saved anywhere; neither audio nor text ends up in the log.
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
import contextlib
import logging
from typing import Any

import aiohttp

from custom_components.h_buddy.backend import Answer, BackendError, Speaker
from homeassistant.config_entries import ConfigEntryState
from homeassistant.core import HomeAssistant

from .client import Person, ServerError
from .const import DOMAIN, NAME, PERMISSIONS
from .phrases import confirms_itself
from .runtime import Runtime
from .texts import Texts, async_texts
from .tools import async_available_tools
from .turn import Turn
from .voice_profile import Profile

_LOGGER = logging.getLogger(__name__)

# The server gives its voice provider one minute, for the transcription and for every part.
VOICE_TIMEOUT = aiohttp.ClientTimeout(total=70, connect=10)
# Shorter than the time H-Buddy waits: only here it is known whether a command was sent.
ANSWER_TIMEOUT = 110
MAX_PART = 4 * 1024 * 1024


async def async_get_voice_backend(hass: HomeAssistant) -> Backend | None:
    """Ready as long as the integration is loaded."""
    entries = hass.config_entries.async_loaded_entries(DOMAIN)
    return Backend(entries[0].runtime_data) if entries else None


class Backend:
    """A `VoiceBackend`."""

    id = DOMAIN
    name = NAME
    supported_permissions = frozenset(PERMISSIONS)

    def __init__(self, runtime: Runtime) -> None:
        """It lives as long as the runtime."""
        self._runtime = runtime

    async def async_open(self, speaker: Speaker) -> Session:
        """Start a conversation. The server hears of it with the first question."""
        return Session(self._runtime, speaker, await async_texts(self._runtime.hass, speaker.language))


class Session:
    """A `VoiceSession`: one conversation of one speaker."""

    def __init__(self, runtime: Runtime, speaker: Speaker, texts: Texts) -> None:
        """A command can only be confirmed within the same session."""
        self._runtime = runtime
        self._speaker = speaker
        self._texts = texts
        self._profile = Profile(runtime.hass, lambda: () if speaker.closed else speaker.permissions())
        self._conversation: str | None = None
        self._opening: asyncio.Task[str] | None = None
        self._turn: Turn | None = None
        # The last answer, with the number of its message.
        self._answer: tuple[Answer, int] | None = None

    @property
    def _person(self) -> Person:
        """How the server knows the speaker, with the exposed cameras if they are allowed."""
        user = self._speaker.user
        return Person(user.id, user.name or self._speaker.name, self._speaker.language, self._profile.cameras(user))

    @contextlib.contextmanager
    def _told_to_person(self) -> Any:
        """Every fault of the server becomes a sentence in the language of the speaker."""
        entry = self._runtime.entry
        if entry.state is not ConfigEntryState.LOADED or entry.runtime_data is not self._runtime:
            # Reloaded meanwhile: whoever asks opens a new conversation.
            raise BackendError("not_found", self._texts.error("not_loaded"))
        try:
            yield
        except ServerError as err:
            raise BackendError(err.code, err.message or self._texts.error(err.code)) from err

    # --- Listening --------------------------------------------------------

    async def async_transcribe(self, wav: bytes) -> str:
        """The words in the recording."""

        async def _send() -> dict[str, Any]:
            form = aiohttp.FormData(quote_fields=False)
            form.add_field("file", wav, filename="question.wav", content_type="audio/wav")
            # A path of its own: the one of the chat may use another provider.
            return await self._runtime.client.json(
                "POST", "/v1/voice/transcription", person=self._person, timeout=VOICE_TIMEOUT, data=form
            )

        with self._told_to_person():
            self._runtime.require_key()
            return str((await self._runtime.async_with_key(_send)).get("text") or "").strip()

    # --- Answering --------------------------------------------------------

    async def _async_conversation(self) -> str:
        if self._conversation is None:
            # If the question is cancelled meanwhile it is created anyway: that way it is known which one to delete.
            self._opening = self._opening or self._runtime.hass.async_create_background_task(
                self._runtime.voice_chats.async_open(self._person), f"{DOMAIN} voice conversation"
            )
            try:
                self._conversation = await asyncio.shield(self._opening)
            finally:
                if self._opening.done():
                    self._opening = None
        return self._conversation

    async def async_ask(self, text: str) -> Answer:
        """A turn with the limits of the speaker."""
        with self._told_to_person():
            self._runtime.require_key()
            conversation = await self._async_conversation()
            tools = await async_available_tools(self._runtime.hass)
            self._turn = turn = Turn(
                self._runtime,
                self._speaker.user,
                self._person,
                conversation,
                {"text": text},
                self._texts,
                tools,
                self._profile,
            )
            try:
                async with asyncio.timeout(ANSWER_TIMEOUT):
                    await turn.async_accepted()
                    spoken, number = await turn.async_text()
            except TimeoutError as err:
                raise ServerError(
                    "timeout", self._texts("cmd_outcome_unknown") if turn.sent else self._texts.error("timeout")
                ) from err
            finally:
                if not turn.finished:
                    turn.block()
                    self.forget_pending()
                    await self._async_stop(turn)
        question = self._runtime.commands.question_aloud(self._speaker.user.id, conversation, self._profile)
        if question is not None and (
            not " ".join(spoken.split()).endswith(" ".join(question.split())) or confirms_itself(spoken)
        ):
            # A yes must answer exactly that question, and no other word may take its place.
            _LOGGER.warning("The answer does not end with the question of the confirmation: command cancelled")
            self.forget_pending()
            question = None
        answer = Answer(
            text=spoken,
            listen_again=question is not None or spoken.rstrip().endswith("?"),
            confirmation=question,
        )
        self._answer = answer, number
        return answer

    async def _async_stop(self, turn: Turn) -> None:
        """Stop the work on the server, which would go on spending."""

        async def _tell() -> None:
            # RuntimeError: the integration was reloaded and its session is closed. Cutting the stream is enough.
            with contextlib.suppress(ServerError, RuntimeError):
                await self._runtime.client.json("POST", f"/v1/conversations/{turn.conversation}/stop", person=self._person)

        await asyncio.gather(_tell(), turn.async_stop())

    # --- Speaking ---------------------------------------------------------

    async def speech(self, answer: Answer) -> AsyncIterator[bytes]:
        """The parts of the answer, as MP3. Each one is paid for, so none is asked for in advance."""
        if self._answer is None or self._answer[0] is not answer:
            raise BackendError("voice_unavailable", self._texts.error("voice_unavailable"))
        number, part, parts = self._answer[1], 0, 1
        while part < parts:
            with self._told_to_person():
                audio, parts = await self._async_part(number, part)
            yield audio
            part += 1

    async def _async_part(self, message: int, part: int) -> tuple[bytes, int]:
        """The audio of a part and how many there are."""

        async def _send() -> tuple[bytes, int]:
            source = await self._runtime.client.open(
                "POST",
                f"/v1/voice/conversations/{self._conversation}/messages/{message}/speech",
                person=self._person,
                timeout=VOICE_TIMEOUT,
                json={"part": part},
            )
            try:
                if source.content_type != "audio/mpeg":
                    raise ServerError("invalid_answer")
                audio = bytearray()
                async for chunk in source.content.iter_any():
                    audio += chunk
                    if len(audio) > MAX_PART:
                        raise ServerError("invalid_answer")
                return bytes(audio), int(source.headers.get("X-Parts", "1"))
            except (aiohttp.ClientError, OSError, TimeoutError, ValueError) as err:
                raise ServerError("server_unreachable") from err
            finally:
                source.close()

        return await self._runtime.async_with_key(_send)

    # --- Commands and end -------------------------------------------------

    def block(self) -> None:
        """No command starts any more for the question in progress."""
        if self._turn is not None:
            self._turn.block()

    def forget_pending(self) -> None:
        """The command that waits can no longer be confirmed."""
        if self._conversation is not None:
            self._runtime.commands.forget(self._speaker.user.id, self._conversation)

    async def async_close(self) -> None:
        """Nothing starts any more, and the conversation is deleted; if it does not work now, later."""
        self._profile.closed = True
        self.block()
        self.forget_pending()
        if self._opening is not None:
            with contextlib.suppress(ServerError):
                self._conversation = await self._opening
        if self._conversation is not None:
            self._runtime.voice_chats.release(self._conversation)
            await self._runtime.voice_chats.async_clean()
