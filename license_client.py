"""Verify device-bound licenses and track single-use reservations locally."""
from functools import lru_cache
import base64
from contextlib import closing
import hashlib
import os
import plistlib
import re
import sqlite3
import subprocess
import sys
from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey

from license_public import PUBLIC_KEY_HEX

PREFIX = "WV1."
KINDS = {1: "single", 2: "perm"}


class LicenseError(Exception):
    pass


@lru_cache(maxsize=1)
def device_id():
    try:
        if sys.platform == "win32":
            import winreg
            with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, r"SOFTWARE\Microsoft\Cryptography",
                                access=winreg.KEY_READ | winreg.KEY_WOW64_64KEY) as key:
                value = winreg.QueryValueEx(key, "MachineGuid")[0]
        elif sys.platform == "darwin":
            result = subprocess.check_output(
                ["/usr/sbin/ioreg", "-rd1", "-c", "IOPlatformExpertDevice", "-a"], timeout=4
            )
            value = plistlib.loads(result)[0]["IOPlatformUUID"]
        else:
            raise LicenseError("当前系统不支持设备绑定")
        if not isinstance(value, str) or not value.strip():
            raise ValueError()
    except (OSError, ValueError, KeyError, IndexError, subprocess.SubprocessError,
            plistlib.InvalidFileException) as exc:
        raise LicenseError("无法读取本机设备标识") from exc
    return hashlib.sha256(("WeverseGrabber/v1/" + value.strip().lower()).encode()).hexdigest()


def normalize_key(value):
    return "".join((value or "").split())


def valid_key(code):
    return bool(re.fullmatch(r"WV1\.[A-Za-z0-9_-]{151}", code))


def require_public_key():
    return Ed25519PublicKey.from_public_bytes(bytes.fromhex(PUBLIC_KEY_HEX))


def verify(code, machine=None):
    if not valid_key(code):
        raise LicenseError("请输入新版离线绑机激活码")
    body = code[len(PREFIX):]
    data = base64.urlsafe_b64decode(body + "=")
    # Reject alternate encodings of the same token.
    if base64.urlsafe_b64encode(data).decode().rstrip("=") != body:
        raise LicenseError("激活码格式无效")
    claim, signature = data[:49], data[49:]
    try:
        require_public_key().verify(signature, claim)
    except (InvalidSignature, ValueError) as exc:
        raise LicenseError("激活码签名无效") from exc
    if claim[0] not in KINDS:
        raise LicenseError("激活码类型无效")
    if claim[17:].hex() != (machine if machine is not None else device_id()):
        raise LicenseError("此激活码属于其他设备")
    return KINDS[claim[0]], claim[1:17].hex()


def ask(action, code, *, state_path, attempt=None, outcome=None):
    if action not in ("activate", "check", "begin", "finish", "confirm_rejected"):
        raise LicenseError("授权操作无效")
    kind, serial = verify(code)
    if kind == "perm":
        return kind
    try:
        fd = os.open(state_path, os.O_CREAT | os.O_WRONLY, 0o600)
        os.close(fd)
        with closing(sqlite3.connect(state_path, timeout=3)) as conn, conn:
            conn.execute("BEGIN IMMEDIATE")
            conn.execute("""CREATE TABLE IF NOT EXISTS single_use (
                serial TEXT PRIMARY KEY, status TEXT NOT NULL, attempt TEXT
            )""")
            row = conn.execute("SELECT status, attempt FROM single_use WHERE serial=?", (serial,)).fetchone()
            if action == "finish":
                if row != ("pending", attempt) or outcome not in ("success", "rejected"):
                    raise LicenseError("找不到对应的待确认预约")
                if outcome == "success":
                    conn.execute("UPDATE single_use SET status='spent', attempt=NULL WHERE serial=?", (serial,))
                else:
                    conn.execute("DELETE FROM single_use WHERE serial=?", (serial,))
            elif action == "confirm_rejected":
                if not row or row[0] != "pending":
                    raise LicenseError("本机没有待确认的预约")
                conn.execute("DELETE FROM single_use WHERE serial=?", (serial,))
            elif row:
                if row[0] == "spent":
                    raise LicenseError("此一次性激活码已使用")
                raise LicenseError("上一次预约结果待确认，请先查看 Weverse 预约记录")
            elif action == "begin":
                if not isinstance(attempt, str) or not re.fullmatch(r"[0-9a-f]{32}", attempt):
                    raise LicenseError("预约编号无效")
                conn.execute("INSERT INTO single_use VALUES (?, 'pending', ?)", (serial, attempt))
    except (OSError, sqlite3.Error) as exc:
        raise LicenseError("无法读写本机授权记录，请检查应用数据目录") from exc
    return kind
