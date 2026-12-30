"""Needs an unpacked MariaDB 11.8 (the "bintar" archive): MARIADB_BASE=/path.

The test database is born in a temporary folder, listens only on 127.0.0.1 and disappears at the end.
"""

import asyncio
import json
import os
import shutil
import signal
import socket
import subprocess
import sys
import time
from pathlib import Path

import pymysql
import pytest
import pytest_asyncio
from aiohttp.test_utils import TestClient, TestServer

from household_server.api import Api
from household_server.db import Database
from household_server.settings import Home, Settings

HERE = Path(__file__).parent
TOKEN = "test-token-0123456789"
KEY = "sk-test-key-SECRET"
PASSWORD = "test-db-password-0123"
TABLES = ("proposals", "tidy_ups", "media", "messages", "entry_versions", "events", "due_dates", "links", "attachments", "entries",
          "operations", "conversations", "daily_usage", "people", "web_pages")


class Mariadb:
    def __init__(self, base: Path, data: Path):
        self.base, self.data = base, data
        with socket.socket() as s:
            s.bind(("127.0.0.1", 0))
            self.port = s.getsockname()[1]
        subprocess.run([base / "scripts/mariadb-install-db", "--no-defaults", f"--basedir={base}", f"--datadir={data}",
                        "--auth-root-authentication-method=normal", "--skip-test-db"], check=True, capture_output=True)
        self.switch_on()

    def switch_on(self):
        # The same options as the app and the compose file.
        self.process = subprocess.Popen(
            [self.base / "bin/mariadbd", "--no-defaults", f"--basedir={self.base}", f"--datadir={self.data}",
             "--socket=s", f"--port={self.port}", "--bind-address=127.0.0.1",
             "--character-set-server=utf8mb4", "--innodb-ft-min-token-size=2", "--innodb-ft-enable-stopword=OFF",
             "--max-connections=50"], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        for _ in range(300):
            try:
                return self.root().close()
            except pymysql.err.OperationalError:
                time.sleep(0.1)
        raise RuntimeError("the test MariaDB does not start")

    def switch_off(self):
        self.process.send_signal(signal.SIGKILL)
        self.process.wait()

    def root(self, db=None):
        return pymysql.connect(host="127.0.0.1", port=self.port, user="root", database=db, autocommit=True,
                               charset="utf8mb4", client_flag=pymysql.constants.CLIENT.MULTI_STATEMENTS,
                               cursorclass=pymysql.cursors.DictCursor)

    def sql(self, text, *values, db="household"):
        with self.root(db) as c, c.cursor() as cur:
            cur.execute(text, values or None)
            rows = cur.fetchall()
            while cur.nextset():
                pass
            return rows

    def settings(self, **more):
        return Settings(token=TOKEN, db_password=PASSWORD, db_host="127.0.0.1", db_port=self.port, **more)


@pytest.fixture(scope="session")
def mariadb(tmp_path_factory):
    base = os.environ.get("MARIADB_BASE")
    if not base:
        pytest.exit("MARIADB_BASE is missing: the folder of an unpacked MariaDB 11.8 (see docs/server.md).", 2)
    data = tmp_path_factory.mktemp("mariadb")
    m = Mariadb(Path(base), data)
    m.sql(f"CREATE DATABASE household; CREATE USER household@'%' IDENTIFIED BY '{PASSWORD}'; "
          "GRANT ALL ON household.* TO household@'%'; GRANT ALL ON other.* TO household@'%'", db=None)
    asyncio.run(Database(m.settings()).migrate())
    yield m
    m.switch_off()
    shutil.rmtree(data, ignore_errors=True)


@pytest.fixture
def settings(mariadb, tmp_path):
    mariadb.sql("SET FOREIGN_KEY_CHECKS=0;" + "".join(f"TRUNCATE {t};" for t in TABLES) + "SET FOREIGN_KEY_CHECKS=1")
    return mariadb.settings(
        data=tmp_path, temporary=tmp_path / "omp", omp_command=(sys.executable, str(HERE / "fake_omp.py")), start_s=10,
        silence_s=1.5, turn_s=20, slot_wait_s=0.5, home=Home(tidy_up=False), exchange_url="", test_addresses=True)


class House:
    """The server seen from Home Assistant."""

    cameras = ""  # what Home Assistant lets the person see
    language = "en"

    def __init__(self, api: Api, http: TestClient, folder: Path):
        self.api, self.http, self.folder = api, http, folder

    def headers(self, user):
        return {"Authorization": f"Bearer {TOKEN}", "X-User-Id": user, "X-User-Name": user.title(),
                "X-User-Cameras": self.cameras, "X-User-Language": self.language}

    async def call(self, method, path, user="anna", status=200, **k):
        async with self.http.request(method, "/v1" + path, headers=self.headers(user), **k) as r:
            body = await r.json()
            assert r.status == status, body
            return body

    async def configure(self, key=KEY, provider="google", **more):
        home = {"language": "en", "time_zone": "Europe/Rome", "currency": "USD", "monthly_limit_usd": 10, "tidy_up": False}
        await self.call("PUT", "/configuration", json=home | {"provider": provider, "api_key": key, **more})

    async def chat(self, user="anna"):
        return (await self.call("POST", "/conversations", user, 201, json={}))["id"]

    async def open(self, chat, text, user="anna", path="/v1/conversations", **k):
        return await self.http.post(f"{path}/{chat}/messages", headers=self.headers(user),
                                    json={"text": text if isinstance(text, str) else script(*text), **k})

    async def write(self, chat, text, user="anna", ha=None, **k):
        """`ha(operation, arguments)` plays Home Assistant: it returns the data, or the text of an error."""
        async with await self.open(chat, text, user, **k) as r:
            assert r.status == 200, await r.text()
            raw = ""
            async for line in r.content:
                raw += line.decode()
                if ha and line.startswith(b"data: ") and "event: ha_request\n" in raw[-len(line) - 30:]:
                    d = json.loads(line[6:])
                    data = ha(d["operation"], d["arguments"])
                    body = {"result": "ok", "data": data} if isinstance(data, dict) else {"result": "error", "message": data}
                    assert await self.call("POST", f"/ha-requests/{d['id']}", user, json=body) == {"accepted": True}
            return events(raw)

    async def tool(self, name, arguments, chat=None, user="anna", ha=None, **k):
        """Makes the fake OMP call a tool. Returns (result, error?, id of the operation)."""
        chat = chat or await self.chat(user)
        ev = await self.write(chat, [["tool", name, arguments], ["text", "ok"]], user, ha, **k)
        r = self.results()[-1]
        op = [d["id"] for e, d in ev if e == "operation"]
        text = r["result"]["content"][0]["text"]
        return (text if r["isError"] else json.loads(text)), r["isError"], (op or [None])[0]

    def diary(self):
        file = self.folder / "omp" / "diary.jsonl"
        if not file.exists():
            return []
        # The last line may still be arriving: only the complete ones.
        return [json.loads(line) for line in file.read_text().split("\n")[:-1]]

    def results(self):
        return [x["result"] for x in self.diary() if "result" in x]

    def commands(self, kind):
        return [x["command"] for x in self.diary() if x.get("command", {}).get("type") == kind]

    async def messages(self, chat, user="anna"):
        return (await self.call("GET", f"/conversations/{chat}/messages", user))["messages"]


def script(*steps):
    if len(steps) == 1 and isinstance(steps[0], dict):
        steps = steps[0]  # {"mistral": steps, "google": steps}
    return "FAKE:" + json.dumps(steps, ensure_ascii=False)


def events(raw):
    out = []
    for block in raw.split("\n\n"):
        if block.startswith("event: "):
            e, d = block.split("\n", 1)
            out.append((e[7:], json.loads(d[6:])))
    return out


def only(ev, name):
    return [d for e, d in ev if e == name]


def said(ev):
    return "".join(d["delta"] for d in only(ev, "text"))


async def until(condition, s=5):
    end = time.monotonic() + s
    while not condition():
        assert time.monotonic() < end, "it never became true"
        await asyncio.sleep(0.02)


@pytest_asyncio.fixture
async def house(settings, tmp_path):
    api = Api(settings)
    async with TestClient(TestServer(api.app())) as http:
        await until(lambda: api.db.ready)
        yield House(api, http, tmp_path)
    await asyncio.sleep(0)
