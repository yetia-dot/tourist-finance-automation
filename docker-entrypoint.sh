#!/bin/sh
# Hosted volumes (Railway, Render, Docker named volumes) are often mounted root-owned.
# Make the data dir writable, then run the app as the unprivileged 'app' user.
set -e
DATA="${DATA_DIR:-/data}"
mkdir -p "$DATA"
if [ "$(id -u)" = "0" ]; then
  [ "$(stat -c %u "$DATA")" = "$(id -u app)" ] || chown -R app:app "$DATA"
  exec setpriv --reuid=app --regid=app --init-groups "$@"
fi
exec "$@"
