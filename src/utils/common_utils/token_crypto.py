from functools import lru_cache

from cryptography.fernet import Fernet, InvalidToken

from utils.common_utils.config_loader import load_config
from utils.common_utils.secrets_loader import get_secret


@lru_cache(maxsize=None)
def _get_fernet():
    """Build the Fernet cipher once per process, using the key stored in AWS Secrets Manager."""
    config = load_config()
    key = get_secret(config["encryption"]["token_key"], config)
    try:
        return Fernet(key)
    except (ValueError, TypeError) as e:
        raise RuntimeError(
            "Token encryption key in AWS secret is not a valid Fernet key. "
            "Generate one with: Fernet.generate_key()"
        ) from e


def encrypt_token(value):
    """Encrypt a plain-text token. Returns None unchanged (e.g. a missing feed_token)."""
    if value is None:
        return None
    return _get_fernet().encrypt(value.encode("utf-8")).decode("utf-8")


def decrypt_token(value):
    """Decrypt a token produced by encrypt_token(). Returns None unchanged."""
    if value is None:
        return None
    try:
        return _get_fernet().decrypt(value.encode("utf-8")).decode("utf-8")
    except InvalidToken as e:
        raise RuntimeError(
            "Unable to decrypt stored token: wrong encryption key, tampered data, "
            "or the row was saved before encryption was enabled. Run login.py again."
        ) from e
