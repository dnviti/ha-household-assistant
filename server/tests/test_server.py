"""What surrounds the API: schema, secrets, start of the program."""

import asyncio
import hashlib
import importlib.util
import json
import os
import re
import socket
import ssl
import subprocess
import sys

import aiohttp
import pytest
from conftest import HERE, PASSWORD, until

from household_server import API, __version__, db, pairing
from household_server.db import Database

ROOT = HERE.parent


@pytest.fixture
def other(mariadb):
    """An empty database."""
    mariadb.sql("CREATE DATABASE other", db=None)
    yield mariadb
    mariadb.sql("DROP DATABASE other", db=None)


def tables(mariadb):
    return {next(iter(r.values())) for r in mariadb.sql("SHOW TABLES", db="other")}


async def test_schema_on_an_empty_database_and_again(other, settings):
    settings.db_name = "other"
    await asyncio.gather(Database(settings).migrate(), Database(settings).migrate())  # two servers together
    made = tables(other)
    assert {"conversations", "entries", "proposals", "schema_version"} <= made and len(made) == 16
    applied = other.sql("SELECT * FROM schema_version", db="other")
    assert [r["version"] for r in applied] == [1]
    await Database(settings).migrate()
    assert other.sql("SELECT * FROM schema_version", db="other") == applied


async def test_a_new_file_is_applied_once_and_half_a_file_is_repeated(other, settings, tmp_path, monkeypatch):
    settings.db_name = "other"
    (tmp_path / "001_a.sql").write_text("-- A comment; with a semicolon;\nCREATE TABLE IF NOT EXISTS a (t VARCHAR(9) DEFAULT 'x;y');\n")
    monkeypatch.setattr(db, "MIGRATIONS", tmp_path)
    await Database(settings).migrate()
    second = tmp_path / "002_b.sql"
    second.write_text("CREATE TABLE IF NOT EXISTS b (n INT);\nINSERT INTO nowhere VALUES (1);\n")
    with pytest.raises(Exception, match="nowhere"):
        await Database(settings).migrate()
    assert [r["version"] for r in other.sql("SELECT version FROM schema_version", db="other")] == [1]
    second.write_text("CREATE TABLE IF NOT EXISTS b (n INT);\nINSERT INTO b VALUES (1);\n")
    for _ in range(2):
        await Database(settings).migrate()
    assert other.sql("SELECT n FROM b", db="other") == [{"n": 1}]
    # An older server must not write in a newer schema.
    second.unlink()
    with pytest.raises(SystemExit, match="newer version"):
        await Database(settings).migrate()


def test_secrets_made_once(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("SECRETS_DIR", str(tmp_path / "secrets"))
    monkeypatch.setattr(sys, "argv", ["household-pairing"])
    assert pairing.main() == 1 and "start the server first" in capsys.readouterr().err
    where = tmp_path / "secrets"
    pairing.create(where)
    files = {f.name: f.read_bytes() for f in where.iterdir()}
    assert set(files) == set(pairing.NAMES) and all(f.stat().st_mode & 0o777 == 0o400 for f in where.iterdir())
    assert re.fullmatch(rb"[0-9a-f]{64}", files["token"]) and files["token"] != files["db_password"]
    pairing.create(where)
    assert {f.name: f.read_bytes() for f in where.iterdir()} == files
    monkeypatch.setenv("PUBLIC_PORT", "9000")
    assert pairing.main() == 0
    out = capsys.readouterr().out
    fingerprint = hashlib.sha256(ssl.PEM_cert_to_DER_cert(files["tls_cert"].decode())).hexdigest()
    assert files["token"].decode() in out and ":9000" in out and files["db_password"].decode() not in out
    assert re.search(r"Fingerprint: ((?:[0-9A-F]{2}:){31}[0-9A-F]{2})$", out, re.M)[1].replace(":", "").lower() == fingerprint


def test_missing_secrets_stop_the_server(tmp_path):
    r = subprocess.run([sys.executable, "-m", "household_server"], capture_output=True, text=True, cwd=ROOT,
                       env={"SECRETS_DIR": str(tmp_path / "empty"), "PATH": "/usr/bin"})
    assert r.returncode != 0 and "Secret not readable" in r.stderr


async def test_the_program_from_nothing(other, tmp_path):
    """Empty folders and empty database: it starts over HTTPS, prepares the schema and answers the health check."""
    where = tmp_path / "secrets"
    pairing.create(where)
    (where / "db_password").chmod(0o600)
    (where / "db_password").write_text(PASSWORD)
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
    environment = os.environ | {
        "SECRETS_DIR": str(where), "DATA_DIR": str(tmp_path / "data"), "TEMP_DIR": str(tmp_path / "tmp"), "DB_HOST": "127.0.0.1",
        "DB_PORT": str(other.port), "DB_NAME": "other", "PORT": str(port), "OMP_COMMAND": f"{sys.executable} {HERE / 'fake_omp.py'}"}
    process = subprocess.Popen([sys.executable, "-m", "household_server"], cwd=ROOT, env=environment, stderr=subprocess.PIPE, text=True)
    data = pairing.pairing(where)
    try:
        def check(*options):
            return subprocess.run([sys.executable, "-m", "household_server.health", *options], cwd=ROOT, env=environment,
                                  capture_output=True).returncode == 0
        await until(check, 15)
        await until(lambda: check("--database"), 15)
        pin = aiohttp.Fingerprint(bytes.fromhex(data["fingerprint"]))
        headers = {"Authorization": f"Bearer {data['token']}", "X-User-Id": "anna"}
        async with aiohttp.ClientSession(f"https://127.0.0.1:{port}", headers=headers) as http:
            async with http.get("/v1/health", ssl=pin) as r:
                health = await r.json()
            assert health == {
                "status": "ok", "api": API, "version": __version__, "configured": False, "database": True, "provider": "", "model": "",
                "fallback": "", "last_fallback_reason": "", "processes": 0, "month_cost_usd": 0.0, "monthly_limit_usd": 10.0,
                "cameras": False}
            async with http.put("/v1/configuration", ssl=pin, json={"provider": "google", "api_key": "k" * 20}) as r:
                assert r.status == 200
            async with http.post("/v1/conversations", ssl=pin) as r:
                chat = (await r.json())["id"]
            async with http.post(f"/v1/conversations/{chat}/messages", ssl=pin, json={"text": "hello"}) as r:
                assert "echo: " in (text := await r.text()) and "event: done" in text
    finally:
        process.terminate()
        _, log = process.communicate(timeout=20)
    assert process.returncode == 0 and data["token"] not in log and "Schema: applied 001_initial.sql" in log


def test_one_version_everywhere():
    """The Supervisor pulls the image with the version of config.yaml, and the integration is released with its server."""
    repository = ROOT.parent
    for file, expression in (("app/config.yaml", r'^version: "(.+)"$'), ("app/Dockerfile", r"^ARG VERSION=(.+)$"),
                             ("app/Dockerfile", r"^ARG SERVER_IMAGE=.+:(.+)$"),
                             ("docker-compose.yml", r"household-assistant-server:(.+)$"),
                             ("custom_components/household_assistant/manifest.json", r'^  "version": "(.+)"')):
        assert set(re.findall(expression, (repository / file).read_text(), re.M)) == {__version__}, (file, expression)


async def test_the_log_says_what_stops_the_schema(other, settings, tmp_path, monkeypatch, caplog):
    settings.db_name = "other"
    monkeypatch.setattr(db, "MIGRATIONS", tmp_path)
    (tmp_path / "001_a.sql").write_text("ALTER TABLE nowhere ADD x INT;\n")
    database = Database(settings)
    database.start()
    await until(lambda: "trying again" in caplog.text)
    await database.close()
    assert "001_a.sql stopped at: ALTER TABLE nowhere ADD x INT (error 1146)" in caplog.text
    assert "Schema not up to date" in caplog.text and "Database not reachable" not in caplog.text
    caplog.clear()
    settings.db_password = "another-password-0123"
    database = Database(settings)
    database.start()
    await until(lambda: "trying again" in caplog.text)
    await database.close()
    assert "Database not reachable (OperationalError 1045)" in caplog.text and settings.db_password not in caplog.text


def test_the_discovery_is_tried_again(tmp_path, monkeypatch, capsys):
    pairing.create(tmp_path)
    monkeypatch.setenv("SECRETS_DIR", str(tmp_path))
    monkeypatch.setenv("SUPERVISOR_TOKEN", "x")
    specification = importlib.util.spec_from_file_location("announce", ROOT.parent / "app" / "announce.py")
    announce = importlib.util.module_from_spec(specification)
    specification.loader.exec_module(announce)
    sent = []

    class Answer:
        def __enter__(self):
            return self

        def __exit__(self, *_):
            return False

    def supervisor(request, timeout):
        sent.append(json.loads(request.data))
        if len(sent) < 3:
            raise OSError("busy")
        return Answer()

    monkeypatch.setattr(announce.health, "main", lambda: 0)
    monkeypatch.setattr(announce.time, "sleep", lambda _: None)
    monkeypatch.setattr(announce.urllib.request, "urlopen", supervisor)
    assert announce.main() == 0 and len(sent) == 3 and sent[0] == sent[2]
    assert sent[0]["service"] == "household_assistant" and set(sent[0]["config"]) == {"host", "port", "token", "fingerprint"}
    out = capsys.readouterr()
    assert sent[0]["config"]["token"] not in out.out + out.err
