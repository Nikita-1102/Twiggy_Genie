"""Password and token primitives (ARCHITECTURE.md section 12).

Passwords are stored only as argon2 hashes; bearer tokens are stored only
as SHA-256 hashes. Plaintext passwords/tokens never touch the database.
"""

import hashlib
import secrets

from argon2 import PasswordHasher
from argon2.exceptions import InvalidHashError, VerifyMismatchError

_hasher = PasswordHasher()


def hash_password(password: str) -> str:
    return _hasher.hash(password)


def verify_password(password: str, password_hash: str) -> bool:
    try:
        return _hasher.verify(password_hash, password)
    except (VerifyMismatchError, InvalidHashError):
        return False


def new_token() -> tuple[str, str]:
    """Return (plain_token_for_caller, token_hash_for_db)."""
    plain = secrets.token_urlsafe(32)
    return plain, hash_token(plain)


def hash_token(plain_token: str) -> str:
    return hashlib.sha256(plain_token.encode("utf-8")).hexdigest()
