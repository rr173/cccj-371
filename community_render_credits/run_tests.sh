#!/usr/bin/env bash
# 可复跑测试入口：无外部依赖，仅需 Python 3.10+ 标准库。
set -euo pipefail
cd "$(dirname "$0")"
python3 -m unittest discover -s tests -v
