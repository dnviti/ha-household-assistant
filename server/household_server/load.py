"""Loads entries into the archive from a JSON file read from the standard input.

  docker compose exec -T server python -m household_server.load --dry-run < entries.json

  {"entries": [{"key": "boiler", "type": "maintenance", "title": "Boiler", "text": "...", "keywords": ["heating"],
                "data": {"source": "manual"}, "entities": [{"entity_id": "climate.boiler"}]}]}

Every entry is an operation that can be undone alone. Repeating it changes nothing: an entry already loaded is not touched, not even if
meanwhile it was changed, archived or undone.
"""

import argparse
import asyncio
import json
import sys

from .archive import Archive, Author
from .db import Database
from .errors import ServiceError, invalid
from .settings import Settings
from .tools import check

AUTHOR = Author("import", "Import")


def parse(text: str) -> list[tuple[str, dict, list[dict]]]:
    """[(key, entry, linked entities)]. A single mistake stops everything, before writing."""
    out, titles = {}, set()
    for v in json.loads(text)["entries"]:
        key, entities = v.pop("key"), v.pop("entities", [])
        if key in out or v["title"] in titles:
            raise invalid(f"{key}: key or title used twice.")
        titles.add(v["title"])
        v["data"] = (v.get("data") or {}) | {"import_key": key}
        try:
            links = [check("link_entry", {"entry_id": 1} | e) for e in entities]
            for link in links:
                del link["entry_id"]
            entry = check("save_entry", v)
            if entry["type"] == "recipe" or "text" not in entry:
                raise invalid("the text is needed, and recipes are saved from the chat or from the page.")
            out[key] = (key, entry, links)
        except ServiceError as err:
            raise invalid(f"{key}: {err.message}") from None
    return list(out.values())


class Loader:
    def __init__(self, db: Database):
        self._db = db
        self._archive = Archive(db)

    async def _loaded(self) -> dict[str, str | None]:
        """{key: operation}. The first version of an entry never changes."""
        async with self._db.transaction() as cur:
            await cur.execute("SELECT JSON_VALUE(content, '$.data.import_key') AS import_key, operation_id FROM entry_versions "
                              "WHERE author = %s AND version = 1", (AUTHOR.user_id,))
            return {r["import_key"]: r["operation_id"] for r in await cur.fetchall()}

    async def load(self, entries: list, dry_run: bool, write=print) -> dict[str, int]:
        done = await self._loaded()
        count = {"new": 0, "already there": 0, "skipped": 0}
        for key, entry, entities in entries:
            if key in done:
                count["already there"] += 1
                continue
            try:
                summary = await self._archive.new_with_entities(AUTHOR, entry, entities, dry_run)
            except ServiceError as err:
                if err.code != "already_exists":
                    raise
                count["skipped"] += 1
                write(f"skipped {key}: {err.message}")
                continue
            count["new"] += 1
            write(f"{'would load' if dry_run else 'loaded'} {key}: {summary}")
        return count

    async def undo(self, which: str, write=print) -> int:
        done = await self._loaded()
        if which != "all" and which not in done:
            raise invalid("Key never loaded.")
        n = 0
        for key, operation in done.items():
            if which in ("all", key):
                try:
                    await self._archive.undo(AUTHOR, operation)
                    n += 1
                except ServiceError as err:
                    write(f"{key}: {err.message}")
        return n


async def main() -> int:
    p = argparse.ArgumentParser(prog="household_server.load")
    p.add_argument("--dry-run", action="store_true", help="check everything and write nothing")
    p.add_argument("--undo", metavar="KEY", help="undo a loaded entry, or `all`")
    a = p.parse_args()
    db = Database(Settings.from_environment())
    try:
        await db.migrate()
        if a.undo:
            print(f"Undone: {await Loader(db).undo(a.undo)}")
        else:
            count = await Loader(db).load(parse(sys.stdin.read()), a.dry_run)
            print(("Dry run, nothing was written. " if a.dry_run else "") + ", ".join(f"{k}: {n}" for k, n in count.items()))
        return 0
    except ServiceError as err:
        print(err.message, file=sys.stderr)
        return 1
    except (ValueError, KeyError, TypeError, AttributeError) as err:
        print(f"File not valid ({type(err).__name__}).", file=sys.stderr)
        return 1
    finally:
        await db.close()


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
