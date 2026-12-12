"""Server-local password recovery; intentionally has no HTTP endpoint."""

import getpass
import sys

from sqlalchemy.orm import Session

from ops.db import SessionLocal
from ops.security.local_auth import PasswordPolicyError, administrator, change_password


def reset_operator_password(session: Session, new_password: str, confirmation: str) -> None:
    """Preserve database/account ciphertext and keys, revoke existing sessions."""
    if new_password != confirmation:
        raise PasswordPolicyError("The new passwords do not match.")
    record = administrator(session)
    if record is None:
        raise ValueError("No operator password is configured. Use initial setup instead.")
    change_password(session, record, new_password)


def main() -> int:
    """Require an interactive server terminal, never a password in process args."""
    if not sys.stdin.isatty():
        print("Use an interactive server terminal for password recovery.", file=sys.stderr)
        return 2
    print("Reset the OPS operator password. Existing browser sessions will be signed out.")
    print("Connected accounts, playlist history and encryption keys will be retained.")
    try:
        password = getpass.getpass("New password (at least 12 characters): ")
        confirmation = getpass.getpass("Confirm new password: ")
        with SessionLocal() as session:
            reset_operator_password(session, password, confirmation)
    except (PasswordPolicyError, ValueError) as exc:
        print(str(exc), file=sys.stderr)
        return 1
    except (KeyboardInterrupt, EOFError):
        print("Password recovery cancelled.", file=sys.stderr)
        return 1
    print("Password updated. Sign in again using the new password.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
