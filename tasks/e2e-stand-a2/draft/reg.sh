#!/usr/bin/env bash
# Регрессия на A2: neral-e2e main (tests/reports) против ветки reports и make check reports; лог — ~/e2e-run/logs/
# Файрвол: на время прогона ufw пускает контейнеры Docker к хосту (подменная модель тестов слушает на хосте);
# правило снимается при любом выходе, в том числе по ошибке или Ctrl-C.
# Аргументы — выбор тестов pytest (по умолчанию tests/reports); make check — только при полном прогоне.
set -Eeuo pipefail
cd ~/e2e-run; mkdir -p logs; log=~/e2e-run/logs/reg-$(date +%Y%m%d-%H%M).log
step() { printf '\n== %s  %s\n' "$(date +%T)" "$*" | tee -a "$log"; }
UFW_RULE=(allow from 172.16.0.0/12 comment e2e-regression)
fw_close() { sudo ufw delete "${UFW_RULE[@]}" >/dev/null 2>&1 && step "файрвол: правило e2e снято" || true; }
step "пакеты: библиотеки chrome-headless-shell, шрифты как в образе, poppler-utils"
sudo DEBIAN_FRONTEND=noninteractive NEEDRESTART_MODE=l apt-get install -y -q libatk1.0-0t64 libatk-bridge2.0-0t64 \
  libxcomposite1 libxdamage1 libxfixes3 libxrandr2 libgbm1 libasound2t64 libatspi2.0-0t64 \
  fontconfig fonts-liberation poppler-utils >>"$log" 2>&1
ldd reports/build/chrome-headless-shell-linux64/chrome-headless-shell | grep "not found" && exit 1 || true
step "venv reports (make venv, пакеты из PyPI)"
[ -x reports/.venv/bin/reports-service ] || make -C reports venv WHEELS= >>"$log" 2>&1
[ -x e2e-main/.venv/bin/pytest ] || { python3 -m venv e2e-main/.venv && e2e-main/.venv/bin/pip install -q pytest httpx; }
tag=$(cd reports && scripts/tag.sh)
docker image inspect "neral-reports/service:$tag" >/dev/null || { echo "нет образа neral-reports/service:$tag — prep.sh"; exit 1; }
step "файрвол: контейнеры Docker → хост открыты на время прогона"
trap fw_close EXIT
sudo ufw "${UFW_RULE[@]}" >>"$log"
step "регрессия: neral-e2e main, ${*:-tests/reports}; REPORTS_TAG=$tag"
set +e
(cd e2e-main && REPORTS_REPO=~/e2e-run/reports REPORTS_TAG=$tag \
  REPORTS_CHROME=~/e2e-run/reports/build/chrome-headless-shell-linux64/chrome-headless-shell \
  DEMO_REPO=/srv/demo/app .venv/bin/pytest -v -s "${@:-tests/reports}") >>"$log" 2>&1
e2e=$?
step "регрессия: код $e2e; $(grep -E '^=+ .*(passed|failed|error)' "$log" | tail -1)"
chk=0
if [ $# -eq 0 ]; then
  step "make check reports"
  make -C reports check >>"$log" 2>&1; chk=$?
  step "make check: код $chk"
fi
grep -E '^(FAILED|ERROR) ' "$log"
exit $(( e2e || chk ))
