#!/usr/bin/env bash
set -euo pipefail

cd "$(dirname "$0")/.."

if [ -f "secrets.enc.env" ]; then
  sudo SOPS_AGE_KEY_FILE=/etc/sops/age/keys.txt \
    sops exec-env secrets.enc.env \
    "docker compose up -d --build"
else
  echo "Warning: secrets.enc.env not found — starting in demo/static-analysis mode." >&2
  sudo docker compose up -d --build
fi

echo "repo-cartographer is running on http://127.0.0.1:8004"
