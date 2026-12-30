#!/bin/bash
# Starts the database and the server, and tells Home Assistant where the server is.
# If one of the two ends the app ends too, so that the Supervisor sees it.
set -euo pipefail

# Neither the server nor the assistant needs the token of the Supervisor.
supervisor_token=${SUPERVISOR_TOKEN:-}
unset SUPERVISOR_TOKEN HASSIO_TOKEN
export HOME=/nonexistent

database=/data/database
run=/run/household
household=(setpriv --reuid 999 --regid 999 --clear-groups --no-new-privs --)

install -d -m 0700 -o 999 -g 999 /data/secrets /data/server "$run"
"${household[@]}" household-pairing --create

if [ ! -d "$database" ]; then
  echo "First start: preparing the database"
  # Prepared apart and then moved: an interruption does not leave half a database.
  rm -rf "$database.new"
  install -d -m 0700 -o 999 -g 999 "$database.new"
  "${household[@]}" mariadb-install-db --no-defaults --datadir="$database.new" --skip-test-db --auth-root-authentication-method=socket \
    --auth-root-socket-user=root > "$run/install.log" 2>&1 || { cat "$run/install.log"; exit 1; }
  sync -f "$database.new"
  mv "$database.new" "$database"
fi

# Runs at every start: after a restored backup password and secrets still agree.
(
  umask 077
  password=$(cat /data/secrets/db_password)
  cat > "$run/start.sql" <<SQL
CREATE DATABASE IF NOT EXISTS household CHARACTER SET utf8mb4;
CREATE USER IF NOT EXISTS household@localhost IDENTIFIED BY '$password';
ALTER USER household@localhost IDENTIFIED BY '$password';
GRANT ALL ON household.* TO household@localhost;
SQL
  chown 999:999 "$run/start.sql"
)

"${household[@]}" mariadbd --no-defaults --datadir="$database" --socket="$DB_SOCKET" --pid-file="$run/database.pid" --skip-networking \
  --init-file="$run/start.sql" --character-set-server=utf8mb4 --innodb-buffer-pool-size=128M --innodb-ft-min-token-size=2 \
  --innodb-ft-enable-stopword=OFF --max-connections=50 --log-warnings=1 &
db=$!
server=

stop() {
  trap - TERM INT
  # The server first: it finishes what it is writing.
  if [ -n "$server" ]; then
    kill -TERM "$server" 2> /dev/null || true
    wait "$server" || true
  fi
  kill -TERM "$db" 2> /dev/null || true
  wait "$db" || true
}
trap 'stop; exit 0' TERM INT

until [ -S "$DB_SOCKET" ]; do
  kill -0 "$db" 2> /dev/null || { echo "The database does not start"; exit 1; }
  sleep 0.2
done
"${household[@]}" python -m household_server &
server=$!

if [ -n "$supervisor_token" ]; then
  SUPERVISOR_TOKEN=$supervisor_token python /opt/app/announce.py &
fi

while kill -0 "$db" 2> /dev/null && kill -0 "$server" 2> /dev/null; do
  wait -n "$db" "$server" || true
done
echo "The database or the server ended"
stop
exit 1
