#!/usr/bin/env bash
# Тег образа по умолчанию: короткий SHA рабочего дерева, -dirty при незакоммиченных изменениях.
set -Eeuo pipefail
cd "$(dirname "$0")/.."
tag=$(git rev-parse --short=12 HEAD 2>/dev/null || echo dev)
[[ -n $(git status --porcelain 2>/dev/null) ]] && tag="$tag-dirty"
echo "$tag"
