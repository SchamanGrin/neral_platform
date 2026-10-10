#!/usr/bin/env bash
# Прогон сквозных тестов service-contract на A2; лог — ~/e2e-run/logs/<время>.log
set -Eeuo pipefail
cd ~/e2e-run; mkdir -p logs
log=logs/$(date +%Y%m%d-%H%M).log
tag=$(cd reports && scripts/tag.sh)
echo "лог: ~/e2e-run/$log; REPORTS_TAG=$tag"
cd e2e && REPORTS_REPO=~/e2e-run/reports DEVOPS_REPO=~/e2e-run/devops REPORTS_TAG=$tag \
  .venv/bin/pytest tests/reports/service-contract -v -s "$@" 2>&1 | tee ../$log | grep -E '::test_|PASSED|FAILED|ERROR|^== |passed|failed'
