"""Manage optional provider credentials without echoing secrets to the terminal."""
from __future__ import annotations

import argparse
from getpass import getpass
import sys

from orchestrator.secure_store import SecureStoreError, delete_secret, set_secret


ACCOUNTS = ("free_cloud_api_key", "paid_byok_api_key")


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    subparsers = parser.add_subparsers(dest="command", required=True)
    store = subparsers.add_parser("store", help="Store a provider key in Windows Credential Manager.")
    store.add_argument("--account", choices=ACCOUNTS, required=True)
    remove = subparsers.add_parser("delete", help="Delete a provider key from Windows Credential Manager.")
    remove.add_argument("--account", choices=ACCOUNTS, required=True)
    args = parser.parse_args()

    try:
        if args.command == "store":
            if not sys.stdin.isatty() or not sys.stdout.isatty():
                print("Credential input requires an interactive terminal; refusing redirected or echoed input.", file=sys.stderr)
                return 2
            value = getpass("Provider API key (input hidden): ").strip()
            if not value:
                print("No credential stored: the supplied value was empty.", file=sys.stderr)
                return 2
            confirmation = getpass("Confirm provider API key (input hidden): ").strip()
            if value != confirmation:
                print("No credential stored: values did not match.", file=sys.stderr)
                return 2
            set_secret(args.account, value)
            value = ""
            confirmation = ""
            print(f"Credential stored in this Windows user's Credential Manager slot: {args.account}.")
            return 0

        confirmation = input(
            f"Type DELETE {args.account} to remove this saved credential: "
        ).strip()
        if confirmation != f"DELETE {args.account}":
            print("Credential deletion cancelled.")
            return 2
        if delete_secret(args.account):
            print(f"Credential deleted: {args.account}.")
        else:
            print(f"No saved credential exists for: {args.account}.")
        return 0
    except (SecureStoreError, ValueError) as exc:
        print(f"Credential operation failed safely ({type(exc).__name__}): {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
