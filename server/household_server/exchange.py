"""Exchange rates of the European Central Bank, only to show the costs: they are stored and limited in dollars.

Read in the background, at most once a day and only when the household does not use dollars. The last good rates stay on disk.
"""

import asyncio
import json
import logging
import re
import time

import aiohttp

from .settings import Settings

log = logging.getLogger(__name__)
DAY_S = 86_400
HOUR_S = 3_600
WAIT = aiohttp.ClientTimeout(total=10)
# In the file: how much of each currency one euro is worth.
RATE = re.compile(r"""currency=['"]([A-Z]{3})['"]\s+rate=['"]([0-9]{1,8}(?:\.[0-9]{1,8})?)['"]""")


def _plausible(rates) -> bool:
    return (isinstance(rates, dict) and all(isinstance(v, (int, float)) and v > 0 for v in rates.values())
            and 0.5 < rates.get("USD", 0) < 2)


class Exchange:
    def __init__(self, settings: Settings):
        self._settings = settings
        self._file = settings.sessions / "exchange.json"
        self.rates: dict[str, float] = {}  # per euro
        self._tried = 0.0  # when the bank was last asked, successfully or not
        self._changed = asyncio.Event()
        self._task: asyncio.Task | None = None

    def show(self, usd: float) -> dict:
        """{cost, currency}, in the currency of the household. Without its rate the cost stays in dollars, and says so."""
        currency = self._settings.home.currency
        rate = 1.0 if currency == "EUR" else self.rates.get(currency)
        if currency == "USD" or not self.rates or rate is None:
            return {"cost": round(usd, 6), "currency": "USD"}
        return {"cost": round(usd / self.rates["USD"] * rate, 6), "currency": currency}

    def start(self) -> None:
        try:
            saved = json.loads(self._file.read_text())
            self._tried = float(saved["tried"])
            if _plausible(saved["rates"]):
                self.rates = saved["rates"]
        except (OSError, ValueError, KeyError, TypeError):
            pass  # Never read, or a damaged file.
        if self._settings.exchange_url:
            self._task = asyncio.create_task(self._every_day())

    def household_changed(self) -> None:
        self._changed.set()

    async def close(self) -> None:
        if self._task:
            self._task.cancel()
            await asyncio.wait([self._task])

    async def _every_day(self) -> None:
        while True:
            self._changed.clear()
            every = DAY_S if self.rates else HOUR_S
            # The upper limit protects from a clock set back.
            left = min(every, self._tried + every - time.time())
            if self._settings.home.currency == "USD":
                left = None
            elif left <= 0:
                await self.refresh()
                continue
            try:
                async with asyncio.timeout(left):
                    await self._changed.wait()
            except TimeoutError:
                pass

    async def refresh(self) -> None:
        self._tried = time.time()
        try:
            async with aiohttp.ClientSession(timeout=WAIT) as http, http.get(self._settings.exchange_url) as r:
                r.raise_for_status()
                rates = {currency: float(rate) for currency, rate in RATE.findall(await r.text())}
            if not _plausible(rates):
                raise ValueError("rates missing or not plausible")
            self.rates = rates
        except (aiohttp.ClientError, OSError, TimeoutError, ValueError) as err:
            log.warning("Exchange rates not read (%s)", type(err).__name__)
        try:
            self._file.write_text(json.dumps({"rates": self.rates, "tried": self._tried}))
        except OSError as err:
            log.warning("Exchange rates not saved (%s)", type(err).__name__)
