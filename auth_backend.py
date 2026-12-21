"""Auth backend selector.

This file is rewritten by build_channels.py before packaging so that each
channel ships exactly one licensing implementation:

  0.4.x (legacy) : device-free key pool, license_legacy.py only
  0.5.x (bound)  : Ed25519 device-bound codes, license_client.py only

The committed version defaults to "bound" for local development. Never branch
on an env var at runtime: a runtime switch would let anyone flip a packaged
0.5.x build back to the legacy check by editing one constant.
"""
AUTH_KIND = "bound"

from license_client import (  # noqa: E402,F401
    LicenseError,
    ask,
    device_id,
    normalize_key,
    valid_key,
    verify,
)
