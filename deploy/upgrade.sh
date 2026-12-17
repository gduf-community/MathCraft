#!/bin/sh
# Run from the extracted deployment directory, after selecting the new version.
set -eu
cd "$(dirname "$0")"
docker compose pull backend frontend redis
sudo install -d -m 700 -o 10001 -g 10001 ../backups
docker compose stop backup frontend backend
docker compose run --rm --no-deps -T -v "$PWD/../backups:/backups" backend python scripts/backup.py deploy
docker compose up -d --wait redis
docker compose run --rm --no-deps -T backend alembic upgrade head
docker compose up -d --wait --force-recreate --no-deps backend frontend
docker compose up -d --wait --force-recreate --no-deps backup
