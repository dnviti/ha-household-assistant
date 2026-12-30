# The household server

The server keeps the archive and the conversations, runs the model through [OMP](https://www.npmjs.com/package/@oh-my-pi/pi-coding-agent),
and is used only by the integration. It needs amd64 or aarch64, about 1.5 GB of disk for the images and up to 2 GB of memory.

- With **Home Assistant OS** (or Supervised) install the app: see [app/DOCS.md](../app/DOCS.md). Nothing of the rest is needed.
- With **Home Assistant Container or Core** use Docker Compose, below.

## Docker Compose

```bash
mkdir household-assistant && cd household-assistant
curl -fO https://raw.githubusercontent.com/dnviti/ha-household-assistant/main/docker-compose.yml
docker compose up -d
docker compose exec server household-pairing
```

The first start makes a random token, a certificate and the password of the database, in the volume `secrets`. The last command prints what
the integration asks for:

```text
Address:     https://<address of this computer>:8765
Token:       4f1c...
Fingerprint: 9A:0B:...
```

Type address and token in Home Assistant and check that the fingerprint shown there is the same. The token opens the whole archive: treat it
like a password. The server answers on port 8765 of the computer; put another one in a file `.env` next to `docker-compose.yml` with
`PORT=9000`. Do not publish it on the internet: only Home Assistant needs it.

**Update**: download `docker-compose.yml` of the new version, then `docker compose up -d`. The server brings the schema of the database up to
date when it starts. Going back to an older version is not possible after the schema changed: restore a backup.

**Health**: `docker compose ps` shows `healthy`. The log (`docker compose logs server`) holds failures and costs, never messages, answers, keys
or tokens.

## Settings

Provider, keys, model, language, time zone, currency, spending limit, reading voice, Frigate and MCP servers are chosen in Home Assistant
and live only in the memory of the server: the integration sends them again after every start.

The environment is only for how the server is installed. The images already set what they need.

| Variable | Default | |
|---|---|---|
| `SECRETS_DIR` | `/secrets` | files `token`, `db_password`, `tls_key`, `tls_cert` |
| `DATA_DIR` | `/data` | attachments and sessions |
| `TEMP_DIR` | `/tmp/omp` | temporary files of OMP |
| `DB_HOST`, `DB_PORT` | `db`, `3306` | |
| `DB_SOCKET` | | Unix socket, instead of host and port |
| `DB_NAME`, `DB_USER` | `household` | the user needs every right on that database |
| `PORT` | `8765` | where it listens, in HTTPS |
| `PUBLIC_ADDRESS`, `PUBLIC_PORT` | | only for what `household-pairing` prints |
| `DIRECT_TOOLS` | | `1`: the model gets every tool at once, without choosing them for the message. It costs more |
| `OMP_COMMAND` | `bun /opt/omp/node_modules/.bin/omp` | |
| `TEST_ADDRESSES` | | `1` lets the configuration change the address of the provider. **Only for tests** |

The database must be MariaDB 11.8 or later with `--innodb-ft-min-token-size=2 --innodb-ft-enable-stopword=OFF`: without them the search misses
short and common words, and the server says so in its log.

## Backup

The app is included in the backups of Home Assistant. With Docker Compose save the database, the data and the secrets:

```bash
umask 077
docker compose exec -T db sh -c 'MYSQL_PWD="$(cat /secrets/db_password)" mariadb-dump -uhousehold --single-transaction household' > household.sql
docker compose exec -T server tar -c -C / data secrets > household.tar
tail -n 1 household.sql    # must say "Dump completed"
```

Keep both files in a safe place: they hold the archive, the conversations and the token. To restore, in an empty folder with
`docker-compose.yml`:

```bash
docker run --rm -i -v household-assistant_data:/data -v household-assistant_secrets:/secrets \
  ghcr.io/dnviti/household-assistant-server:0.1.0 tar -x -C / < household.tar
docker compose up -d db --wait
docker compose exec -T db sh -c 'MYSQL_PWD="$(cat /secrets/db_password)" mariadb -uhousehold household' < household.sql
docker compose up -d
```

With the same secrets Home Assistant reconnects by itself.

## Deleting everything

- **App**: uninstalling it always deletes its data at once. Copies stay only in the backups of Home Assistant.
- **Docker Compose**: `docker compose down` stops the server and keeps the data. In the folder of `docker-compose.yml`, this deletes archive,
  conversations, attachments, token and certificate, and cannot be undone:

  ```bash
  docker compose down --volumes
  ```

  Delete the copies made for the [backup](#backup) too.

Then remove the integration in **Settings > Devices & services**: it holds the keys of the providers.

## Loading entries from a file

To fill the archive with what you already have, write a JSON file (its format is at the top of
[load.py](../server/household_server/load.py)) and try it first:

```bash
docker compose exec -T server python -m household_server.load --dry-run < entries.json
docker compose exec -T server python -m household_server.load < entries.json
```

Each entry can be undone alone with `--undo KEY`, or all of them with `--undo all`. Loading the same file twice changes nothing.

## Schema

The files in [server/household_server/migrations](../server/household_server/migrations) are applied in order by the server when it starts;
the table `schema_version` remembers which ones. A file already published never changes: a new change is a new file, written so that it can
run again if it stopped half way.

| Table | Content |
|---|---|
| `conversations`, `messages` | personal chats, with their cost |
| `entries`, `entry_versions` | the archive and every version of each entry |
| `events`, `due_dates`, `links` | what happened, what has to be done, entries and entities tied together |
| `attachments` | uploaded files; the content is on disk, once for each fingerprint |
| `operations` | every write, with what is needed to undo it |
| `proposals`, `tidy_ups` | the nightly tidy-up |
| `media`, `web_pages` | camera pictures shown and internet addresses seen in each conversation |
| `daily_usage`, `people` | cost of each day; names of who deleted their conversations |

## How it protects the household

- The model can only call the tools in [tools.py](../server/household_server/tools.py). It has no shell and no files: OMP runs with its own tools
  off, except reading web pages and searching, and those ask the server first
  ([omp_internet.js](../server/household_server/omp_internet.js)).
- All the traffic of OMP passes through a proxy inside the server, which lets out only the provider and, while an allowed page is being read, public
  addresses. Private addresses and the IPv6 network of the server itself are refused. The server does not know the public address of your home: what
  your router shows there, and devices on other IPv6 networks of yours, count as the internet. Do not leave anything there without a password.
- Only addresses written by a person, found by a search or present in a page already read can be opened.
- Commands go to Home Assistant, which decides, asks for confirmation and runs them. After text written by others entered a conversation, the
  server tells Home Assistant, which then asks for everything.
- Passwords, PINs and card numbers are refused by the archive.

These checks reduce the risk of a hostile page or document; they do not remove it.

## Development

```bash
cd server
uv venv --python 3.13 && uv pip install -r requirements.txt && uv pip install -r requirements-test.txt
export MARIADB_BASE=/path/of/mariadb-11.8.9-linux-systemd-x86_64    # the unpacked "bintar" archive
ruff check . && python -m pytest
```

`poppler-utils` and `openssl` must be installed. The tests start their own database and use a fake OMP and fake providers: no network, no
cost. The tests of `test_internet_real.py` run only with the real OMP: `bun install --frozen-lockfile` in a copy of `server/omp`, then
`OMP_COMMAND="bun /path/node_modules/.bin/omp"`.

**Updating OMP**: change the version in `server/omp/package.json`, run `bun install` there and commit `bun.lock`. Then run the tests with the
real OMP: they check that its own tools stay off, that the internet passes through the checks, and the format of its messages. A new tool of OMP
could also take the name of one of ours.

**Images**: `docker build -t household-assistant-server server`, then
`docker build -t household-assistant-app --build-arg SERVER_IMAGE=household-assistant-server app`.

**Release**: integration, server and app have one version, written in `server/household_server/__init__.py`, `app/config.yaml`,
`app/Dockerfile`, `docker-compose.yml` and `custom_components/household_assistant/manifest.json`; a test checks that they agree.

1. Push the tag `v<version>` and let the workflow "Server" finish: it tests, builds and publishes both images.
2. The first time only: GitHub creates the packages as private. Make `household-assistant-server` and `household-assistant-app` public in their
   settings, then try `docker pull ghcr.io/dnviti/household-assistant-app:<version>` after `docker logout ghcr.io`.
3. Only then bring the version to the default branch: the Supervisor offers the update as soon as it is there, and the image must exist.

To build the images of a version again, run the workflow by hand and choose its tag. Run on a branch it tests and builds, and publishes nothing.
