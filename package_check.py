"""Packaged self-check for the offline licence backend of the current channel.

Run with `--verify-package`: the app uses a temporary data directory, exercises
the licensing backend and exits, so a build can be validated without touching
the user's real configuration.

Only the backend that was packaged is imported (auth_backend picks it at build
time), so a 0.5.x build never ships the legacy checker and vice versa.
"""
import base64
import secrets

from auth_backend import AUTH_KIND, LicenseError
from release_info import APP_CHANNEL, APP_VERSION, CHANNEL_REPOSITORIES, UPDATE_REPOSITORY, available_update, version_channel


def _check_bound(state_path):
    import license_client as backend
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
    from cryptography.hazmat.primitives.serialization import Encoding, PublicFormat

    backend.require_public_key()
    machine = backend.device_id()
    if len(machine) != 64:
        raise RuntimeError("机器码读取失败")
    key = Ed25519PrivateKey.generate()
    claim = b"\x01" + secrets.token_bytes(16) + bytes.fromhex(machine)
    code = "WV1." + base64.urlsafe_b64encode(claim + key.sign(claim)).decode().rstrip("=")
    original = backend.PUBLIC_KEY_HEX
    backend.PUBLIC_KEY_HEX = key.public_key().public_bytes(Encoding.Raw, PublicFormat.Raw).hex()
    try:
        if backend.ask("activate", code, state_path=state_path) != "single":
            raise RuntimeError("离线激活失败")
        other_machine = ("a" if machine[0] != "a" else "b") + machine[1:]
        try:
            backend.verify(code, machine=other_machine)
        except backend.LicenseError as error:
            if "其他设备" not in str(error):
                raise
        else:
            raise RuntimeError("其他设备被错误放行")
        attempt = "a" * 32
        backend.ask("begin", code, state_path=state_path, attempt=attempt)
        backend.ask("finish", code, state_path=state_path, attempt=attempt, outcome="success")
        try:
            backend.ask("activate", code, state_path=state_path)
        except backend.LicenseError as error:
            if "已使用" not in str(error):
                raise
        else:
            raise RuntimeError("一次性码被重复使用")
    finally:
        backend.PUBLIC_KEY_HEX = original


def _check_legacy(state_path):
    import license_legacy as backend

    serial = "VERF2345ABCD"
    perm = "-".join([serial[0:4], serial[4:8], serial[8:12], backend._key_derive(serial, False)])
    single = "-".join([serial[0:4], serial[4:8], serial[8:12], backend._key_derive(serial, True)])
    if backend.ask("activate", perm, state_path=state_path) != "perm":
        raise RuntimeError("永久码激活失败")
    if backend.ask("activate", single, state_path=state_path) != "single":
        raise RuntimeError("一次性码激活失败")
    try:
        backend.verify("AAAA-BBBB-CCCC-DDDD")
    except backend.LicenseError:
        pass
    else:
        raise RuntimeError("伪造码被错误放行")
    attempt = "a" * 32
    backend.ask("begin", single, state_path=state_path, attempt=attempt)
    backend.ask("finish", single, state_path=state_path, attempt=attempt, outcome="success")
    try:
        backend.ask("activate", single, state_path=state_path)
    except backend.LicenseError as error:
        if "已使用" not in str(error):
            raise
    else:
        raise RuntimeError("一次性码被重复使用")


def verify_package(state_path):
    if AUTH_KIND != APP_CHANNEL or version_channel(APP_VERSION) != APP_CHANNEL:
        raise RuntimeError("授权模块、版本号和更新渠道不一致")
    if UPDATE_REPOSITORY != CHANNEL_REPOSITORIES[APP_CHANNEL]:
        raise RuntimeError("更新仓库和授权渠道不一致")
    major, minor, patch = (int(piece) for piece in APP_VERSION.split("."))
    next_tag = f"v{major}.{minor}.{patch + 1}"
    other_tag = "v0.5.0" if APP_CHANNEL == "legacy" else "v0.4.3"
    for platform, suffix in (("darwin", "dmg"), ("win32", "exe")):
        asset = {"name": f"installer-{APP_CHANNEL}.{suffix}", "size": 1, "state": "uploaded"}
        update = available_update({"tag_name": next_tag, "assets": [asset]}, platform)
        if update is None or not update.url.startswith(f"https://github.com/{UPDATE_REPOSITORY}/"):
            raise RuntimeError("本渠道更新地址验证失败")
        try:
            available_update({"tag_name": other_tag, "assets": [asset]}, platform)
        except ValueError:
            pass
        else:
            raise RuntimeError("更新器放行了其他渠道的版本")
    if AUTH_KIND == "bound":
        _check_bound(state_path)
    elif AUTH_KIND == "legacy":
        _check_legacy(state_path)
    else:
        raise RuntimeError(f"未知授权渠道：{AUTH_KIND}")
    print(f"[verify-package] {AUTH_KIND} 渠道自检通过")
