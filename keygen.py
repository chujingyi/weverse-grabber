"""Seller-only tool for creating offline device-bound licenses."""
import argparse
import base64
import os
from pathlib import Path
import re
import secrets

from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from cryptography.hazmat.primitives.serialization import Encoding, NoEncryption, PrivateFormat, PublicFormat

ROOT = Path(__file__).resolve().parent
DEFAULT_KEY = ROOT.parent / "授权私钥_仅卖家" / "ed25519.key"


def public_hex(key):
    return key.public_key().public_bytes(Encoding.Raw, PublicFormat.Raw).hex()


def load_signing_key(path):
    from license_public import PUBLIC_KEY_HEX

    key = Ed25519PrivateKey.from_private_bytes(Path(path).read_bytes())
    if public_hex(key) != PUBLIC_KEY_HEX:
        raise ValueError("签发私钥与客户端公钥不匹配")
    return key


def issue(key, machine, kind):
    machine = "".join(machine.split()).lower()
    if not re.fullmatch(r"[0-9a-f]{64}", machine):
        raise ValueError("机器码应为软件复制的 64 位十六进制文本")
    claim = bytes([{"single": 1, "perm": 2}[kind]]) + secrets.token_bytes(16) + bytes.fromhex(machine)
    return "WV1." + base64.urlsafe_b64encode(claim + key.sign(claim)).decode("ascii").rstrip("=")


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--key-file", type=Path, default=DEFAULT_KEY)
    commands = parser.add_subparsers(dest="action", required=True)
    commands.add_parser("init")
    mint = commands.add_parser("issue")
    mint.add_argument("--machine", required=True)
    mint.add_argument("--kind", choices=("single", "perm"), default="single")
    args = parser.parse_args()
    try:
        if args.action == "init":
            if args.key_file.resolve().is_relative_to(ROOT):
                raise ValueError("请把签发私钥放在项目仓库之外")
            public_file = ROOT / "license_public.py"
            if not args.key_file.exists():
                if public_file.exists():
                    raise ValueError("已配置公钥，请恢复原私钥，避免已发授权失效")
                args.key_file.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
                key = Ed25519PrivateKey.generate()
                fd = os.open(args.key_file, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
                with os.fdopen(fd, "wb") as file:
                    file.write(key.private_bytes(Encoding.Raw, PrivateFormat.Raw, NoEncryption()))
            else:
                key = Ed25519PrivateKey.from_private_bytes(args.key_file.read_bytes())
            expected = f'PUBLIC_KEY_HEX = "{public_hex(key)}"\n'
            if public_file.exists() and public_file.read_text() != expected:
                raise ValueError("现有公钥与私钥不匹配，请恢复原私钥，避免已发授权失效")
            public_file.write_text(expected)
            print("签发密钥已就绪，公钥已配置")
        else:
            print(issue(load_signing_key(args.key_file), args.machine, args.kind))
    except (OSError, ValueError) as exc:
        parser.exit(1, f"{exc}\n")


if __name__ == "__main__":
    main()
