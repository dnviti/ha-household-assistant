"""What a voice assistant must offer to answer through H-Buddy.

Another integration provides one by having a module called `h_buddy.py` with

    async def async_get_voice_backend(hass: HomeAssistant) -> VoiceBackend | None

It is asked before every new conversation and when the settings are open, so it must be cheap. It returns None while the
integration is not loaded: the speaker then says that its assistant is missing, it never uses another one.

H-Buddy keeps the link, the pairing, the identity, the audio, the interruptions and the rule for confirmations: a "yes" can
count only on the same link, after a question that was read to the end, when it is spoken as its follow-up or typed on the
page of the board. In every other case `forget_pending` is called first. The backend decides what can be seen, what is risky
and what a valid "yes" is.
"""

from __future__ import annotations

from collections.abc import AsyncIterator
from dataclasses import dataclass
from typing import Protocol

from homeassistant.auth.models import User

# The switches of each speaker. A backend lists the ones it understands and only those are shown.
PERMISSIONS = ("commands", "cameras", "archive_read", "archive_edit", "private_data", "internet")


class BackendError(Exception):
    """Something the person has to be told.

    `code` is one of the codes of the H-Buddy protocol, at most 23 characters. `not_found` and `conversation_busy` have a
    meaning in `VoiceSession.async_ask`: the question was not accepted, and may be asked again in a new conversation.
    """

    def __init__(self, code: str, message: str) -> None:
        """`message` is a sentence for the person, already in their language."""
        super().__init__(f"{code}: {message}")
        self.code = code
        self.message = message


class Speaker(Protocol):
    """One paired H-Buddy, on one link."""

    id: str  # lower-case MAC address with colons
    name: str
    user: User  # system generated, not an administrator, local network only
    language: str
    closed: bool  # the link is gone: nothing may start any more

    def permissions(self) -> frozenset[str]:
        """The switches that are on right now, among those the backend supports. Ask again before every action."""


@dataclass(frozen=True, slots=True, kw_only=True)
class Answer:
    """The answer to one question."""

    text: str
    listen_again: bool  # it ends with a question
    # The exact question a pending command waits on. The text must end with it, or the command is dropped. It must not
    # contain the words that confirm it: the microphone could hear them.
    confirmation: str | None


class VoiceSession(Protocol):
    """One conversation of one speaker. Its questions come one at a time."""

    async def async_transcribe(self, wav: bytes) -> str:
        """The words in a WAV file (PCM, 16 bit, mono, 16 kHz); an empty string if there are none."""

    async def async_ask(self, text: str) -> Answer:
        """Answer a question. Cancelling the task stops the work and its cost."""

    def speech(self, answer: Answer) -> AsyncIterator[bytes]:
        """The spoken answer, in order. Each part is a whole audio file (MP3, WAV, ...) shorter than two minutes.

        A part is asked for while the one before it plays, never earlier, and at most three are played: a short first part
        makes the answer start sooner. Write it as an async generator: it is closed as soon as nobody listens any more.
        """

    def block(self) -> None:
        """From now until the next `async_ask` no command may start."""

    def forget_pending(self) -> None:
        """A command that waits for a confirmation can no longer be confirmed."""

    async def async_close(self) -> None:
        """Delete the conversation wherever it is stored. Called once, when nothing is running."""


class VoiceBackend(Protocol):
    """An assistant that can be chosen for a speaker."""

    id: str
    name: str
    supported_permissions: frozenset[str]

    async def async_open(self, speaker: Speaker) -> VoiceSession:
        """Start a conversation."""
