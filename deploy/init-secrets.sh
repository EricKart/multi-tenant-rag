#!/bin/sh
# Creates .env with random local secrets. Existing values are never changed; only missing ones are added.
set -eu
cd "$(dirname "$0")/.."
umask 077
touch .env
r() { openssl rand -hex 24; }
get() { sed -n "s/^$1=//p" .env; }
add() { grep -q "^$1=" .env || { echo "$1=$2" >> .env; echo "added $1"; }; }
add POSTGRES_PASSWORD "$(r)"
add APP_DB_PASSWORD "$(r)"
add REDIS_PASSWORD "$(r)"
add QDRANT_API_KEY "$(r)"
add GRAFANA_PASSWORD "$(r)"
add EIP_JWT_SECRET "$(r)"
add EIP_BOOTSTRAP_TOKEN "$(r)"
add EIP_OWNER_DSN "postgresql://eip_owner:$(get POSTGRES_PASSWORD)@127.0.0.1:55432/eip"
add EIP_APP_DSN "postgresql://eip_app:$(get APP_DB_PASSWORD)@127.0.0.1:55432/eip"
add EIP_REDIS_URL "redis://:$(get REDIS_PASSWORD)@127.0.0.1:56379/0"
add EIP_QDRANT_URL "http://127.0.0.1:56333"
add EIP_QDRANT_API_KEY "$(get QDRANT_API_KEY)"
chmod 600 .env
