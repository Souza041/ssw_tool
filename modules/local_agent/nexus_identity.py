"""IT-managed Nexus account password verification; never used for SSW login."""
from __future__ import annotations

import hashlib
import hmac
import secrets


SCRYPT_N = 1 << 15


def hash_password(password: str) -> str:
    if not 12 <= len(password) <= 256:
        raise ValueError("Senha Nexus deve ter entre 12 e 256 caracteres.")
    salt = secrets.token_bytes(16)
    digest = hashlib.scrypt(password.encode("utf-8"), salt=salt, n=SCRYPT_N, r=8, p=1,
                            dklen=32, maxmem=64 * 1024 * 1024)
    return f"scrypt${SCRYPT_N}${salt.hex()}${digest.hex()}"


def verify_password(password: str, encoded: str) -> bool:
    try:
        method, n_text, salt_text, digest_text = encoded.split("$")
        n = int(n_text)
        if method != "scrypt" or n != SCRYPT_N or len(password) > 256:
            return False
        expected = bytes.fromhex(digest_text)
        digest = hashlib.scrypt(password.encode("utf-8"), salt=bytes.fromhex(salt_text),
                                n=n, r=8, p=1, dklen=len(expected), maxmem=64 * 1024 * 1024)
        return hmac.compare_digest(digest, expected)
    except (TypeError, ValueError):
        return False
