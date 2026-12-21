#!/bin/bash
# 用法：bash build.sh --channel legacy --version 0.4.3 --verify
set -e
cd -- "$(dirname -- "$0")"
exec python3 build_channels.py "$@"
