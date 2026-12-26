#!/usr/bin/env bash
# Install Ubuntu's Docker packages if needed and start the local HTTPS stack.
# Run as the deployment owner so the exported public certificate belongs to them.
set -euo pipefail
cd "$(dirname "$0")/.."
test -f .env
if ! command -v docker >/dev/null || ! docker compose version >/dev/null 2>&1; then
    sudo apt-get update
    sudo apt-get install -y docker.io docker-compose-v2
fi
sudo systemctl enable --now docker
sudo docker compose up -d --build --wait
# Export the public CA certificate only. The signing key stays in the Caddy volume.
certificate=$(mktemp ./mediaman-root.XXXXXX)
trap 'rm -f "$certificate"' EXIT
sudo docker compose exec -T caddy cat /data/caddy/pki/authorities/local/root.crt > "$certificate"
openssl x509 -in "$certificate" -noout -fingerprint -sha256
mv "$certificate" mediaman-root.crt
sudo docker compose ps
