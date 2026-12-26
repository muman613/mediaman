"""Create a private Compose configuration for a local MediaMan HTTPS server."""

import argparse
import ipaddress
import os
import re
import secrets
from pathlib import Path


def main() -> None:
    """Validate the local endpoint and generate independent keys once."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("address", type=ipaddress.IPv4Address, help="Pi LAN IPv4 address")
    parser.add_argument("--host", help="Optional local DNS name resolving to that address")
    args = parser.parse_args()
    private_ranges = ("10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16")
    if not args.address.is_loopback and not any(
        args.address in ipaddress.IPv4Network(network) for network in private_ranges
    ):
        parser.error("Use a private LAN address or 127.0.0.1 for testing.")
    host = args.host or str(args.address)
    if not all(re.fullmatch(r"[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?", label)
               for label in host.split(".")):
        parser.error("Use a DNS hostname without a scheme, path or port.")

    config = Path(__file__).resolve().parents[1] / ".env"
    try:
        with os.fdopen(os.open(config, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "w") as file:
            file.write(f"MEDIAMAN_BIND={args.address}\nMEDIAMAN_HOST={host}\n")
            file.write(f"MEDIAMAN_ADMIN_TOKEN={secrets.token_hex(32)}\n")
            file.write(f"MEDIAMAN_SESSION_KEY={secrets.token_hex(32)}\n")
    except FileExistsError:
        parser.error(f"{config} already exists. Reuse its keys and edit the address if needed.")
    print(f"Created {config} for https://{host}/")


if __name__ == "__main__":
    main()
