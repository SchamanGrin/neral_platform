#!/usr/bin/env bash
# Удалённая часть C2 acceptance (neral_platform#12): выполняется на временной A2 VM от root,
#   sudo bash /home/e2e/c2/remote.sh <каталог дерева>
# Дерево (git archive --prefix=tree/ <SHA> lab e2e) уже распаковано на ВМ; GITEA_HOST читается из
# /home/e2e/c2/host (входящий публичный адрес ВМ из state, не внешний SNAT-адрес). Сценарий ближайшего блока:
# fake pytest A2 → unittest API/shell → setup.sh (по абсолютному пути, lib.sh рядом) → health/TLS →
# forget временных секретов → повторный setup без второго admin. Revoke/backup/restore — отдельный блок.
# Каждая стадия — с реальным deadline (`timeout`) и явной проверкой rc; любая ошибка → немедленный rc≠0,
# «done» печатается только после успеха всех стадий. Вывод маскируется по GITEA_HOST; секретов не печатает.
#
# Общий deadline (ревью блока 8, п.2): REMOTE_DEADLINE_S (по умолчанию 1200 с = 20 мин) — один бюджет на все стадии;
# таймаут каждой стадии = min(заявленный, остаток бюджета), поэтому сумма стадий не может превысить бюджет.
# Бюджет + запас на cleanup (delete + API-сверка) должны укладываться в TTL ВМ: TTL 30 мин = 20 мин remote + 10 мин cleanup.
# Внешний `timeout` на ssh не нужен; если он всё же стоит — он должен быть больше бюджета, иначе он убивает скрипт
# раньше внутреннего deadline (остаток *.raw в этом случае чистит trap EXIT ниже).
# Вход:  $1 — каталог дерева; /home/e2e/c2/host — GITEA_HOST; /home/e2e/c2/admin_user — логин администратора (не секрет,
#        из devops/servers/gitea/inventory.env, передаётся файлом, не argv).
set -euo pipefail
exec </dev/null
umask 022
export DEBIAN_FRONTEND=noninteractive

TREE=${1:?нужен каталог дерева}
HOSTF=/home/e2e/c2/host
ADMINF=/home/e2e/c2/admin_user
LOG=/home/e2e/c2
REMOTE_DEADLINE_S=${REMOTE_DEADLINE_S:-1200}
[[ $REMOTE_DEADLINE_S =~ ^[0-9]+$ && $REMOTE_DEADLINE_S -gt 0 ]] || { echo "FAIL REMOTE_DEADLINE_S: нужно целое > 0"; exit 11; }
[[ -d $TREE/lab/gitea && -f $TREE/e2e/stand/a2/a2.py ]] || { echo "FAIL tree: нет lab/gitea или e2e/stand/a2/a2.py"; exit 11; }
GITEA_HOST=$(tr -d ' \t\n' < "$HOSTF")
[[ $GITEA_HOST =~ ^[A-Za-z0-9]([A-Za-z0-9.-]*[A-Za-z0-9])?$ ]] || { echo "FAIL host: пустой/неверный файл host"; exit 11; }
GITEA_ADMIN_USER=$(tr -d ' \t\n' < "$ADMINF")
[[ $GITEA_ADMIN_USER =~ ^[A-Za-z0-9][A-Za-z0-9_-]{1,39}$ ]] || { echo "FAIL admin_user: пустой/неверный файл admin_user (логин администратора Gitea)"; exit 11; }
install -d -m 700 "$LOG"
# Немаскированный вывод стадий живёт только в *.raw на время стадии. Удаление при любом исходе: после стадии — сразу,
# при SIGTERM/INT/HUP — немедленно (стадия запускается в фоне и ждётся прерываемым `wait`, иначе bash дочитывал бы
# текущую команду до её таймаута с открытым .raw — найдено проверкой trap в круге ревью), при выходе — trap EXIT.
# SIGKILL не ловится — поэтому внешний `timeout` на ssh не должен быть меньше внутреннего бюджета (см. выше).
RAW_OUT=
RUN_PID=
cleanup_raw() { rm -f -- "$LOG"/*.raw; }
on_signal() {
  local sig=$1
  if [[ -n $RUN_PID ]]; then kill -TERM -- "-$RUN_PID" 2>/dev/null || kill -TERM -- "$RUN_PID" 2>/dev/null; fi
  cleanup_raw
  echo "FAIL: remote.sh прерван сигналом $sig; *.raw удалены" >&2
  exit 143
}
trap cleanup_raw EXIT
trap 'on_signal TERM' TERM
trap 'on_signal INT' INT
trap 'on_signal HUP' HUP
T0=$(date +%s)
DEADLINE=$((T0 + REMOTE_DEADLINE_S))
left() { local l=$((DEADLINE - $(date +%s))); ((l > 0)) || l=0; echo "$l"; }
# `timeout` в argv самого ssh-процесса не участвует; deadline ниже — настоящие (SIGTERM, затем SIGKILL).
mask() { sed -E "s/\b${GITEA_HOST//./\\.}\b/[host]/g"; }
stage() { echo "== $(date -u +%FT%TZ) +$(( $(date +%s) - T0 ))s (остаток бюджета $(left)s) stage: $*"; }

# run <имя> <timeout_s> <rc_при_отказе> <команда...> — полный вывод в $LOG/<имя>.out (маскированный), rc проверяется сразу.
run() {
  local name=$1 to=$2 failrc=$3; shift 3
  [[ $to =~ ^[0-9]+$ && $to -gt 0 ]] || { echo "FAIL run: плохой timeout"; return 90; }
  local budget; budget=$(left)
  if ((budget <= 0)); then echo "FAIL $name: общий deadline ${REMOTE_DEADLINE_S}s исчерпан до стадии"; RAW_OUT=; return "$failrc"; fi
  ((to <= budget)) || to=$budget                     # стадия не может выйти за общий бюджет
  # стадия — в своей группе процессов (setsid), в фоне; `wait` прерывается сигналом → on_signal убивает группу и чистит .raw
  setsid timeout --foreground -k 10 "$to" "$@" > "$LOG/$name.raw" 2>&1 < /dev/null &
  RUN_PID=$!
  set +e
  wait "$RUN_PID"; local rc=$?
  RUN_PID=
  set -e
  # немаскированный вывод остаётся только в переменной (не в файле): по нему проверяем содержание (SAN, версия),
  # в $LOG уходит маскированный. Найдено dry-прогоном: grep GITEA_HOST по маскированному .out всегда ложен.
  RAW_OUT=$(cat "$LOG/$name.raw"); rm -f "$LOG/$name.raw"
  mask <<<"$RAW_OUT" > "$LOG/$name.out"
  echo "-- $name rc=$rc; хвост вывода:"; tail -n 12 "$LOG/$name.out" | sed 's/^/   /'
  if [[ $rc -eq 124 || $rc -eq 137 ]]; then echo "FAIL $name: превышен deadline ${to}s"; return "$failrc"; fi
  if [[ $rc -ne 0 ]]; then echo "FAIL $name: rc=$rc"; return "$failrc"; fi
  return 0
}
# raw_has <строка> — содержательная проверка по немаскированному выводу последней стадии (RAW_OUT); GITEA_HOST в файл не попадает.
raw_has() { [[ $RAW_OUT == *"$1"* ]]; }

remote_main() {
  stage "system: cloud-init и apt locks"
  # SSH открывается раньше конца cloud-init; `status --wait` может вернуть nonzero (degraded) — это не отказ
  # (пакеты ниже ставятся всё равно), отказ — только выход за deadline; locks ожидаем ограниченно (не дольше остатка бюджета).
  local ci_to=$(( $(left) < 300 ? $(left) : 300 ))
  set +e; timeout --foreground -k 10 "$ci_to" cloud-init status --wait >/dev/null 2>&1; ci=$?; set -e
  [[ $ci -eq 124 || $ci -eq 137 ]] && { echo "FAIL cloud-init не завершён за ${ci_to}s"; exit 10; }
  for _ in $(seq 1 60); do
    (( $(left) > 0 )) || { echo "FAIL dpkg locks: общий deadline исчерпан"; exit 10; }
    fuser /var/lib/dpkg/lock-frontend /var/lib/dpkg/lock /var/lib/apt/lists/lock >/dev/null 2>&1 || break
    sleep 3
  done
  run apt_update 300 10 apt-get update -q
  run apt_venv 600 10 apt-get install -y -q --no-install-recommends python3-venv

  stage "fake pytest A2 (test_gitea.py, test_ctl.py)"
  run venv_create 120 12 python3 -m venv /home/e2e/venv
  # pytest + httpx: conftest/st_kit тянут lib/a2api.py -> httpx (зависимости e2e/pyproject.toml); без httpx — rc 4 (блок 9)
  run pip_pytest 300 12 /home/e2e/venv/bin/pip install -q pytest httpx
  run pytest_a2 600 13 /home/e2e/venv/bin/python -m pytest -q -p no:cacheprovider \
    "$TREE/e2e/tests/platform/e2e-stand-a2/test_gitea.py" "$TREE/e2e/tests/platform/e2e-stand-a2/test_ctl.py"

  stage "unittest: клиент API + shell конфиги"
  run unittest_api 600 14 env PYTHONDONTWRITEBYTECODE=1 python3 -W error::ResourceWarning \
    -m unittest discover -s "$TREE/lab/scripts" -p test_gitea_api.py
  run unittest_shell 600 14 env PYTHONDONTWRITEBYTECODE=1 python3 -W error::ResourceWarning \
    -m unittest discover -s "$TREE/lab/gitea" -p 'test_setup_backup_restore.py'

  stage "setup.sh по абсолютному пути (lib.sh рядом в /opt/gitea)"
  install -d -m 755 /opt/gitea
  install -m 644 "$TREE/lab/gitea/compose.yaml" "$TREE/lab/gitea/Caddyfile" /opt/gitea/
  install -m 755 "$TREE/lab/gitea/lib.sh" "$TREE/lab/gitea/setup.sh" "$TREE/lab/gitea/admin-creds.sh" /opt/gitea/
  run setup1 900 20 env GITEA_HOST="$GITEA_HOST" GITEA_ADMIN_USER="$GITEA_ADMIN_USER" bash /opt/gitea/setup.sh

  stage "версия, health, TLS"
  run version 60 21 docker exec gitea gitea --version
  [[ $RAW_OUT =~ 28\.4\.0 ]] || { echo "FAIL version: не 28.4.0"; exit 21; }
  run health_local 60 21 curl -fsS -o /dev/null -w '%{http_code}\n' http://127.0.0.1:3000/api/healthz
  run health_tls 60 21 curl -fsS -o /dev/null -w '%{http_code}\n' --cacert /opt/gitea/certs/gitea.crt "https://$GITEA_HOST/api/healthz"
  run cert_san 60 21 openssl x509 -in /opt/gitea/certs/gitea.crt -noout -subject -enddate -ext subjectAltName
  raw_has "$GITEA_HOST" || { echo "FAIL cert: SAN без GITEA_HOST"; exit 21; }
  run docker_ps 60 21 docker ps --format '{{.Names}} {{.Image}} {{.Status}}'
  for c in gitea gitea-caddy; do raw_has "$c " || { echo "FAIL docker_ps: нет контейнера $c"; exit 21; }; done

  stage "временные секреты: forget → повторный setup (без второго admin)"
  run creds_status1 60 22 bash /opt/gitea/admin-creds.sh status
  run creds_forget 60 22 bash /opt/gitea/admin-creds.sh forget --yes
  run creds_status2 60 22 bash /opt/gitea/admin-creds.sh status
  run setup2 600 22 env GITEA_HOST="$GITEA_HOST" GITEA_ADMIN_USER="$GITEA_ADMIN_USER" bash /opt/gitea/setup.sh
  run admin_list 60 22 docker exec gitea gitea --config /etc/gitea/app.ini admin user list --admin
  # реальный формат вывода — таблица, выровненная ПРОБЕЛАМИ (блок 9), не TSV; считаем строки с именем во 2-м столбце
  n=$(awk 'NR > 1 && NF >= 2' <<<"$RAW_OUT" | grep -c . || true)
  [[ $n -eq 1 ]] || { echo "FAIL admin_list: администраторов $n, ожидался 1"; exit 22; }
  raw_has "$GITEA_ADMIN_USER" || { echo "FAIL admin_list: в списке нет администратора $GITEA_ADMIN_USER"; exit 22; }
  run creds_status3 60 22 bash /opt/gitea/admin-creds.sh status

  stage "done rc=0 (ближайший блок: pytest/unittest/setup/TLS/повторный setup; израсходовано $(( $(date +%s) - T0 ))s из бюджета ${REMOTE_DEADLINE_S}s)"
  return 0
}

if [[ ${BASH_SOURCE[0]} == "$0" ]]; then
  remote_main
fi
