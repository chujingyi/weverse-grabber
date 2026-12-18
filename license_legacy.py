"""Legacy key-pool licensing for the 0.4.x channel.

Old codes look like XXXX-XXXX-XXXX-XXXX and are validated purely offline:
the last group is an HMAC checksum derived from the first three groups, so
codes are not bound to any device. This module is only packaged into 0.4.x
builds; the 0.5.x channel packages license_client (Ed25519, device bound)
and never contains this file.
"""
import hashlib
import hmac
import os
import re
import sqlite3
from contextlib import closing

# Bound to every key in the shipped key list. Never change: it invalidates
# all previously issued codes.
SECRET = "1a305d05de7db7b150e042ece8a8477c"
KEY_ALPHABET = "23456789ABCDEFGHJKLMNPQRSTUVWXYZ"


class LicenseError(Exception):
    pass


def normalize_key(value):
    return (value or "").strip().upper().replace(" ", "")


def _key_derive(serial, single=False):
    msg = (serial + "|SINGLE") if single else serial
    digest = hmac.new(SECRET.encode(), msg.encode(), hashlib.sha256).hexdigest()
    n = int(digest[:5], 16)
    return "".join(KEY_ALPHABET[(n >> (5 * i)) & 0x1F] for i in range(4))


def check_key(key):
    """Return (format valid, is single-use)."""
    k = normalize_key(key)
    parts = k.split("-")
    if len(parts) != 4 or any(len(p) != 4 for p in parts):
        return False, False
    if any(c not in KEY_ALPHABET for c in "".join(parts)):
        return False, False
    serial = "".join(parts[:3])
    if _key_derive(serial, single=False) == parts[3]:
        return True, False
    if _key_derive(serial, single=True) == parts[3]:
        return True, True
    return False, False


def valid_key(code):
    return check_key(code)[0]


def verify(code, machine=None):
    ok, single = check_key(code)
    if not ok:
        raise LicenseError("激活码无效，请检查是否复制完整（形如 XXXX-XXXX-XXXX-XXXX）")
    serial = "".join(normalize_key(code).split("-")[:3])
    return ("single" if single else "perm"), serial


def device_id():
    raise LicenseError("此版本不需要机器码，直接粘贴激活码即可")


def ask(action, code, *, state_path, attempt=None, outcome=None, used_keys=()):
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
            if used_keys:
                serials = set()
                for used_key in used_keys:
                    if isinstance(used_key, str) and check_key(used_key) == (True, True):
                        serials.add("".join(normalize_key(used_key).split("-")[:3]))
                conn.executemany(
                    """INSERT INTO single_use VALUES (?, 'spent', NULL)
                       ON CONFLICT(serial) DO UPDATE SET status='spent', attempt=NULL
                       WHERE single_use.status <> 'spent'""",
                    ((used_serial,) for used_serial in serials),
                )
                # 历史核销须先落盘，即使接下来的激活因已使用而失败。
                conn.commit()
                conn.execute("BEGIN IMMEDIATE")
            row = conn.execute(
                "SELECT status, attempt FROM single_use WHERE serial=?", (serial,)
            ).fetchone()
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
