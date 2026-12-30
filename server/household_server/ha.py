"""Questions and commands to Home Assistant during a turn.

Home Assistant always calls the server: the request leaves as a `ha_request` event in the stream of the answer, and the data come
back with a POST. Every request has a random id, is valid once and ends with the turn. Commands are checked, confirmed and run by
Home Assistant: nothing here decides what is risky.
"""

import asyncio
import secrets
from collections.abc import Callable

from .errors import ServiceError, invalid, not_found

WAIT_S = 20
READINGS = ("find_entities", "read_entities", "entity_history", "statistics", "energy")
COMMANDS = ("control_home", "run_confirmed")


class HaRequests:
    def __init__(self):
        self._open: dict[str, asyncio.Future] = {}

    async def ask(self, send: Callable, stopped: asyncio.Event, operation: str, arguments: dict, **more) -> dict:
        key = secrets.token_hex(16)
        answer = self._open[key] = asyncio.get_running_loop().create_future()
        stop = asyncio.create_task(stopped.wait())
        try:
            send("ha_request", id=key, operation=operation, arguments=arguments, **more)
            await asyncio.wait({answer, stop}, timeout=WAIT_S, return_when=asyncio.FIRST_COMPLETED)
            if not answer.done():
                raise ServiceError(503, "ha_silent", "Stopped." if stopped.is_set() else
                                   "Home Assistant did not answer in time: the data are not available now.")
            return answer.result()
        finally:
            stop.cancel()
            del self._open[key]
            if answer.done():
                answer.exception()

    def answer(self, key: str, body: dict) -> None:
        waiting = self._open.get(key)
        if waiting is None or waiting.done():
            raise not_found("request")
        result, data = body.get("result"), body.get("data")
        if result == "ok" and isinstance(data, dict):
            waiting.set_result(data)
        elif result == "error":
            waiting.set_exception(ServiceError(503, "ha_error", "Home Assistant: "
                                               + str(body.get("message") or "data not available.")[:500]))
        else:
            raise invalid("`result` and `data` are needed.")
