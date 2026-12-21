"""Prepare the universal CFFI extension needed to package the Mac app."""

import importlib.util
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
import zipfile


def prepare(output):
    output.mkdir(parents=True, exist_ok=True)
    cffi_spec = importlib.util.find_spec("_cffi_backend")
    if not cffi_spec or not cffi_spec.origin:
        raise RuntimeError("请先安装 cffi==2.1.1")
    extension = Path(cffi_spec.origin)
    with TemporaryDirectory() as tmp:
        tmp = Path(tmp)
        slices = []
        for platform in ("macosx_11_0_arm64", "macosx_10_15_x86_64"):
            subprocess.run(
                [sys.executable, "-m", "pip", "download", "--only-binary=:all:",
                 "--no-deps", "--platform", platform, "--dest", str(tmp), "cffi==2.1.1"],
                check=True,
            )
            wheel = next(tmp.glob(f"cffi-2.1.1-*-{platform}.whl"))
            target = tmp / f"{platform}.so"
            with zipfile.ZipFile(wheel) as archive:
                target.write_bytes(archive.read(extension.name))
            slices.append(str(target))
        universal = output / extension.name
        subprocess.run(["lipo", "-create", *slices, "-output", str(universal)], check=True)
        subprocess.run(["codesign", "--force", "--sign", "-", str(universal)], check=True)
        archs = subprocess.check_output(["lipo", "-archs", str(universal)], text=True).split()
        if not {"arm64", "x86_64"}.issubset(archs):
            raise RuntimeError("CFFI 扩展缺少 Intel 或 Apple 芯片架构")


if __name__ == "__main__":
    prepare(Path(sys.argv[1]))
