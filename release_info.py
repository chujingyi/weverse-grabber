"""Version metadata and the GitHub release feed used by the update checker."""

import re
from dataclasses import dataclass
from urllib.parse import quote

APP_VERSION = "0.4.1"
# This repository must expose its releases to customers without a GitHub login.
UPDATE_REPOSITORY = "chujingyi/weverse-grabber"
UPDATE_FEED_URL = f"https://api.github.com/repos/{UPDATE_REPOSITORY}/releases/latest"

ASSET_SUFFIXES = {"win32": ".exe", "darwin": ".dmg"}


def version_tuple(version):
    if not isinstance(version, str):
        raise ValueError("无效的版本号")
    match = re.fullmatch(r"v?([0-9]+)\.([0-9]+)(?:\.([0-9]+))?", version)
    if not match:
        raise ValueError("无效的版本号")
    return tuple(int(part or 0) for part in match.groups())


@dataclass(frozen=True)
class Update:
    version: str
    filename: str
    url: str
    size: int


def available_update(release, platform, current=APP_VERSION):
    """Find the downloadable installer for the current platform."""
    tag = release["tag_name"]
    if release.get("draft") or release.get("prerelease"):
        return None
    if version_tuple(tag) <= version_tuple(current):
        return None
    suffix = ASSET_SUFFIXES.get(platform)
    if suffix is None:
        raise ValueError("当前系统没有可用的安装包")

    for asset in release["assets"]:
        name = asset.get("name")
        size = asset.get("size")
        if (
            asset.get("state") == "uploaded"
            and isinstance(name, str)
            and name.lower().endswith(suffix)
            and not any(char in name for char in '/\\:*?"<>|')
            and name.isprintable()
            and type(size) is int
            and size > 0
        ):
            url = (
                f"https://github.com/{UPDATE_REPOSITORY}/releases/download/"
                f"{tag}/{quote(name, safe='')}"
            )
            return Update(tag.removeprefix("v"), name, url, size)
    raise ValueError("最新版尚未提供当前系统的安装包")
