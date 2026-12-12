import argparse
import asyncio
import secrets
import sys

from app.db.auth_repo import create_user, issue_key_for_email, revoke_api_key
from app.db.run_repo import purge_expired_runs


def _generate_raw_api_key() -> str:
    return f"ra_{secrets.token_urlsafe(32)}"


async def _run_command(args: argparse.Namespace) -> int:
    if args.command == "create-user":
        user = await create_user(email=args.email)
        print(f"Created/loaded user: id={user.id} email={user.email}")
        if args.issue_key:
            raw_key = _generate_raw_api_key()
            _, key_row = await issue_key_for_email(email=args.email, raw_key=raw_key, label="cli")
            print(f"Issued API key (key_id={key_row.id}) — save it now, it will not be shown again:")
            print(raw_key)
        return 0

    if args.command == "issue-key":
        raw_key = _generate_raw_api_key()
        try:
            user, key_row = await issue_key_for_email(email=args.email, raw_key=raw_key, label="cli")
        except ValueError as exc:
            print(f"Error: {exc}", file=sys.stderr)
            return 1
        print(f"Issued API key for user={user.id} (key_id={key_row.id}) — save it now, it will not be shown again:")
        print(raw_key)
        return 0

    if args.command == "revoke-key":
        revoked = await revoke_api_key(key_id=args.key_id)
        if not revoked:
            print(f"Error: API key '{args.key_id}' not found.", file=sys.stderr)
            return 1
        print(f"Revoked API key: {args.key_id}")
        return 0

    if args.command == "purge-expired":
        deleted = await purge_expired_runs(retention_days=args.days)
        print(f"Purged {deleted} expired runs.")
        return 0

    return 1


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m app.admin", description="Admin CLI for user and API key management."
    )
    subparsers = parser.add_subparsers(dest="command", required=True)

    p_create = subparsers.add_parser("create-user", help="Create a user by email")
    p_create.add_argument("--email", required=True, help="User email address")
    p_create.add_argument("--issue-key", action="store_true", help="Also issue an initial API key")

    p_issue = subparsers.add_parser("issue-key", help="Issue a new API key for an existing user")
    p_issue.add_argument("--email", required=True, help="User email address")

    p_revoke = subparsers.add_parser("revoke-key", help="Revoke an API key by ID")
    p_revoke.add_argument("--key-id", required=True, help="API key ID (key_...)")

    p_purge = subparsers.add_parser("purge-expired", help="Purge runs older than retention window")
    p_purge.add_argument("--days", type=int, default=None, help="Retention days (defaults to RUN_RETENTION_DAYS)")

    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    return asyncio.run(_run_command(args))


if __name__ == "__main__":
    sys.exit(main())
