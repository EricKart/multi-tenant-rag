#!/bin/sh
# Creates .env with random local secrets. Never overwrites an existing file.
set -eu
cd "$(dirname "$0")/.."
[ -e .env ] && { echo ".env already exists"; exit 0; }
umask 077
r() { openssl rand -hex 24; }
OWNER=$(r); APP=$(r); REDIS=$(r); QDRANT=$(r)
cat > .env <<EOF
POSTGRES_PASSWORD=$OWNER
APP_DB_PASSWORD=$APP
REDIS_PASSWORD=$REDIS
QDRANT_API_KEY=$QDRANT
EIP_OWNER_DSN=postgresql://eip_owner:$OWNER@127.0.0.1:55432/eip
EIP_APP_DSN=postgresql://eip_app:$APP@127.0.0.1:55432/eip
EIP_REDIS_URL=redis://:$REDIS@127.0.0.1:56379/0
EIP_QDRANT_URL=http://127.0.0.1:56333
EIP_QDRANT_API_KEY=$QDRANT
EIP_JWT_SECRET=$(r)
EIP_BOOTSTRAP_TOKEN=$(r)
EOF
echo "wrote .env"
