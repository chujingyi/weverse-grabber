"""Run packaged offline licensing checks with temporary data and test keys."""
import base64
import secrets

from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from cryptography.hazmat.primitives.serialization import Encoding, PublicFormat

import license_client


def verify_package(state_path):
    license_client.require_public_key()
    machine = license_client.device_id()
    if len(machine) != 64:
        raise RuntimeError("机器码读取失败")
    key = Ed25519PrivateKey.generate()
    claim = b"\x01" + secrets.token_bytes(16) + bytes.fromhex(machine)
    code = "WV1." + base64.urlsafe_b64encode(claim + key.sign(claim)).decode().rstrip("=")
    original = license_client.PUBLIC_KEY_HEX
    license_client.PUBLIC_KEY_HEX = key.public_key().public_bytes(Encoding.Raw, PublicFormat.Raw).hex()
    try:
        if license_client.ask("activate", code, state_path=state_path) != "single":
            raise RuntimeError("离线激活失败")
        other_machine = ("a" if machine[0] != "a" else "b") + machine[1:]
        try:
            license_client.verify(code, machine=other_machine)
        except license_client.LicenseError as error:
            if "其他设备" not in str(error):
                raise
        else:
            raise RuntimeError("其他设备被错误放行")
        attempt = "a" * 32
        license_client.ask("begin", code, state_path=state_path, attempt=attempt)
        license_client.ask("finish", code, state_path=state_path, attempt=attempt, outcome="success")
        try:
            license_client.ask("activate", code, state_path=state_path)
        except license_client.LicenseError as error:
            if "已使用" not in str(error):
                raise
        else:
            raise RuntimeError("已核销的一次性码被重新激活")
    finally:
        license_client.PUBLIC_KEY_HEX = original
