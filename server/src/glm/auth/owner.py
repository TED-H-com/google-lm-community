"""Compare owner credentials before applying notebook token shape rules."""

import base64
import binascii
import hmac

from pydantic import SecretStr


def owner_secret(owner: SecretStr | str | None) -> str | None:
    if owner is None:
        return None
    raw = owner.get_secret_value() if isinstance(owner, SecretStr) else owner
    value = raw.strip()
    return value or None


def matches_owner(owner: SecretStr | None, candidate: bytes) -> bool:
    expected = owner_secret(owner)
    return expected is not None and hmac.compare_digest(candidate, expected.encode())


def matches_owner_header(owner: SecretStr | None, header: bytes) -> bool:
    scheme, separator, candidate = header.partition(b" ")
    return bool(separator and scheme.lower() == b"bearer" and matches_owner(owner, candidate))


def matches_owner_authorization(owner: SecretStr | None, header: bytes) -> bool:
    """Bearer or Basic password, compared before any publisher-prefix rule."""
    if matches_owner_header(owner, header):
        return True
    scheme, separator, value = header.partition(b" ")
    if not (separator and scheme.lower() == b"basic"):
        return False
    try:
        decoded = base64.b64decode(value, validate=True)
    except (ValueError, binascii.Error):
        return False
    _username, password_separator, password = decoded.partition(b":")
    return bool(password_separator) and matches_owner(owner, password)
