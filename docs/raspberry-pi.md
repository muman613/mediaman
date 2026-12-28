# Run MediaMan on a Raspberry Pi with local HTTPS

This deployment uses three containers. Caddy listens on the Pi's LAN address on TCP port 443 and manages a private certificate. Gunicorn runs the MediaMan web interface and REST API behind Caddy. MediaMan sends live updates to browsers over HTTPS and publishes container changes to Mosquitto for services on a private Docker network. SQLite holds the catalog, permissions and media in a persistent Docker volume. The Pi needs no public DNS record or router port forwarding.

## Prepare the Pi

Use 64-bit Raspberry Pi OS or 64-bit Ubuntu, Python 3, Docker Engine and the Docker Compose plugin. Docker recommends its Debian ARM64 packages for 64-bit Raspberry Pi OS. [Docker installation instructions](https://docs.docker.com/engine/install/debian/)

On Ubuntu 22.04 with the Ubuntu packages available, run the configuration command below first. Then use `bash scripts/start-ubuntu.sh` to install Docker and Compose if missing, start the services with `sudo` and export the public certificate. Use `sudo docker compose` for later administrative commands if your account lacks access to the Docker socket.

```bash
# Check the OS architecture, Docker access and current LAN addresses.
dpkg --print-architecture
docker version
docker compose version
ip -br -4 addr
```

Look for `arm64` and the address on the Pi's Ethernet or Wi-Fi interface. Reserve that address in the router's DHCP settings so it stays stable. Make sure TCP port 443 is available. Use the same account and Compose project directory for future upgrades.

## Start the server

Copy the project to the Pi and open a terminal in the project directory. Replace `192.168.1.50` with the Pi's LAN address. To use a local DNS name, add `--host media.home.arpa` to the configuration command and ensure the name resolves to that address on client devices.

```bash
# Generate the administrator and session keys once, then build and start the services.
python3 scripts/configure-https.py 192.168.1.50
docker compose up -d --build --wait
docker compose ps
```

The script creates a private `.env` file and refuses to overwrite it. Keep the file on the Pi. For a local test on a workstation, use `127.0.0.1` as the address. The only host port published is 443. Use the full `https://` URL.

## Verify the certificate and sign in

Caddy creates a local certificate authority and automatically renews the server certificate. Each client needs the public root certificate to verify the server. [Caddy local HTTPS documentation](https://caddyserver.com/docs/automatic-https#local-https)

```bash
# Export the public certificate and record its fingerprint on the Pi.
docker compose cp caddy:/data/caddy/pki/authorities/local/root.crt ./mediaman-root.crt
openssl x509 -in mediaman-root.crt -noout -fingerprint -sha256
```

Copy only `mediaman-root.crt` to each client over a trusted connection. Compare the SHA-256 fingerprint on the client with the value on the Pi. Leave private keys in the Caddy volume. For an application that supports a custom CA, use the certificate directly.

```bash
# Verify the certificate chain, hostname and API response from the client.
curl --cacert mediaman-root.crt https://192.168.1.50/health
```

Expect `{"status":"ok"}`. For browser access, install the verified root certificate as a trusted certificate authority in the client's browser or operating system. Open `https://192.168.1.50/` or the configured name. Use the administrator key from the `MEDIAMAN_ADMIN_TOKEN` entry in the Pi's private `.env` file. Readers use their own tokens. See the [web walkthrough](user-guide.md#use-the-web-interface).

## Operate the server

```bash
# Inspect service status and recent startup messages.
docker compose ps
docker compose logs --tail=50 caddy mediaman mosquitto

# Use the same catalog from the command line.
docker compose exec mediaman mediaman --help

# Stop the services and later restart them with the existing volumes.
docker compose stop
docker compose start
```

Run `docker compose up -d --build --wait` after updating the source. Keep the `catalog` volume for media and permissions, the `caddy_data` volume for certificate identity and the `.env` file for the keys. Back up the stopped volumes and configuration together in protected storage. Removing the volumes deletes the catalog and the trusted CA. A new CA requires distributing a new root certificate.

This deployment starts with an empty SQLite catalog. An existing PostgreSQL catalog stays on its original server. For an existing SQLite catalog, stop its writers and make a backup before transferring `catalog.sqlite3` and any `pending-audit.sqlite3` into the deployment volume.
